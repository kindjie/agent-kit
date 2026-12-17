"""Shared subscription policy for registered Claude Code homes.

Never inspect credential contents. Claude Code owns authentication and reports
the current identity. Refuse ambiguous routing before invoking it.
"""
from contextlib import contextmanager
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import sys
import time

from agent_quota_accounts import Home, inventory_hint, read_inventory


class Refused(ValueError):
  """Only stable codes, never subprocess output, paths or settings."""


class ClaudeHome(Home):
  @property
  def state(self):
    root = self.path if self.role == "lane" else self.path.parent
    return root / ".claude.json"

  @property
  def projects(self):
    return self.path / "projects"

  def lock(self, refresh=False):
    return self.path / (".agent-kit.refresh.lock" if refresh
                        else ".agent-kit.lock")


@cache
def warn_fallback(invalid):
  reason = ("Invalid inventory. " + inventory_hint("claude") if invalid else
            "For registered homes, omit --claude-file and unset "
            "CLAUDE_STATE_FILE and CLAUDE_CONFIG_DIR.")
  print("Warning: using single-home Claude quota.", reason, file=sys.stderr)


def claude_inventory(custom=False, *, strict=False):
  homes = read_inventory("claude", "default", ClaudeHome)
  if homes is None:
    return None
  override = os.environ.get("CLAUDE_CONFIG_DIR")
  if (homes and not custom and not os.environ.get("CLAUDE_STATE_FILE")
      and (not override or any(Path(override) == h.path for h in homes))):
    return homes
  if strict:
    raise Refused("claude_registration_unverified")
  warn_fallback(not homes)
  return None


def validate_home(home):
  directories = [(home.path, home.role == "lane")]
  if home.role == "lane":
    directories.append((home.path.parent, True))
  for directory, private in directories:
    info = directory.lstat()
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
        or (mode != 0o700 if private else mode & 0o022)):
      raise Refused("claude_home_unsafe")
  for path in (home.state, home.path / ".credentials.json"):
    try:
      info = path.lstat()
    except FileNotFoundError:
      continue
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
        or info.st_nlink != 1):
      raise Refused("claude_state_redirected")


@contextmanager
def lock_home(home, *, exclusive=False, deadline=None, create=False):
  """The child inherits the open description. Never explicitly unlock it."""
  validate_home(home)
  refresh = deadline is not None
  flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
  fd = os.open(home.lock(refresh), flags | (os.O_CREAT if create else 0), 0o600)
  try:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
      raise Refused("claude_lock_unsafe")
    while True:
      try:
        mode = fcntl.LOCK_EX if exclusive or refresh else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        break
      except BlockingIOError:
        if not refresh or time.monotonic() >= deadline:
          raise Refused("claude_home_busy") from None
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    yield fd
  finally:
    os.close(fd)


OVERRIDES = {
  "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
  "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR",
  "ANTHROPIC_ORGANIZATION_ID", "ANTHROPIC_WORKSPACE_ID",
  "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
  "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
  "CLAUDE_CODE_GATEWAY_URL", "CLAUDE_CODE_MANAGED_SETTINGS_PATH",
}
PREFIXES = ("CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_", "ANTHROPIC_FEDERATION_",
            "ANTHROPIC_IDENTITY_", "ANTHROPIC_FOUNDRY_", "ANTHROPIC_VERTEX_",
            "ANTHROPIC_GOOGLE_CLOUD_", "ANTHROPIC_AWS_", "ANTHROPIC_BEDROCK_")


def check_env(env):
  if any(
      name.upper() in OVERRIDES or name.upper().startswith(PREFIXES)
      for name in env):
    raise Refused("claude_auth_override")


def present(path):
  try:
    path.lstat()
  except FileNotFoundError:
    return False
  return True


def managed_settings():
  if sys.platform == "darwin":
    root = Path("/Library/Application Support/ClaudeCode")
    prefs = Path("/Library/Managed Preferences")
    for folder in (prefs, prefs / pwd.getpwuid(os.getuid()).pw_name):
      if present(folder / "com.anthropic.claudecode.plist"):
        raise Refused("claude_managed_profile")
  else:
    root = Path("/etc/claude-code")
  yield root / "managed-settings.json"
  fragments = root / "managed-settings.d"
  if present(fragments):
    yield from (p for p in fragments.iterdir() if p.suffix == ".json")


def project_roots(cwd):
  for root in (cwd, *cwd.parents):
    yield root
    dotgit = root / ".git"
    if not present(dotgit):
      continue
    if dotgit.is_file():
      line = dotgit.read_text().strip()
      if not line.startswith("gitdir: "):
        raise Refused("claude_worktree_unknown")
      gitdir = root / line[8:]
      common = gitdir / "commondir"
      if present(common):
        yield (gitdir / common.read_text().strip()).resolve().parent
    break


def check_settings(data):
  if not isinstance(data, dict):
    raise Refused("claude_settings_invalid")
  if not isinstance(data.get("env", {}), dict):
    raise Refused("claude_settings_invalid")
  if ("apiKeyHelper" in data or "forceLoginGatewayUrl" in data
      or "forceLoginOrgUUID" in data
      or data.get("forceLoginMethod", "claudeai") != "claudeai"
      or "CLAUDE_CONFIG_DIR" in data.get("env", {})):
    raise Refused("claude_auth_override")
  check_env(data.get("env", {}))
  if "settings" in data:
    check_settings(data["settings"])


def environment(home, env, cwd):
  check_env(env)
  validate_home(home)
  base = Path.home() / ".config"
  for config in {base, Path(env.get("XDG_CONFIG_HOME") or base)}:
    profiles = config / "anthropic"
    if any(present(profiles / name)
           for name in ("active_config", "configs/default.json")):
      raise Refused("claude_profile_present")
  paths = {home.path / "settings.json", home.path / "remote-settings.json",
           *managed_settings()}
  for root in project_roots(cwd.resolve()):
    paths.update(root / ".claude" / name
                 for name in ("settings.json", "settings.local.json"))
  for path in paths:
    if not present(path):
      continue
    if not path.is_file():
      raise Refused("claude_settings_invalid")
    try:
      check_settings(json.loads(path.read_text(encoding="utf-8")))
    except (TypeError, UnicodeError, json.JSONDecodeError, RecursionError):
      raise Refused("claude_settings_invalid") from None
  result = dict(env)
  result.pop("CLAUDE_CONFIG_DIR", None)
  if home.role == "lane":
    result["CLAUDE_CONFIG_DIR"] = str(home.path)
  return result


def identity(raw, home=None):
  if not isinstance(raw, dict) or not (
      raw.get("loggedIn") is True and raw.get("authMethod") == "claude.ai"
      and raw.get("apiProvider") == "firstParty"):
    return None
  if home and raw.get("configDirectory") != str(home.path):
    return None
  email, org, plan = (raw.get(k) for k in ("email", "orgId", "subscriptionType"))
  if not all(isinstance(v, str) and v.strip() and len(v) <= 320
             and all(c.isprintable() for c in v) for v in (email, org, plan)):
    return None
  key = hashlib.sha256(json.dumps([email.strip().casefold(), org]).encode())
  return {"key": key.hexdigest(), "label": email.strip(), "plan": plan}
