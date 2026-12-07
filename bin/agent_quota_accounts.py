"""Account registration and eligible alternate snapshots for quota readers."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
from typing import NamedTuple


class CodexHome(NamedTuple):
  label: str
  role: str
  run: bool
  path: Path

  def registration(self):
    return {"label": self.label, "role": self.role, "run": self.run}


def codex_inventory():
  """Return desktop first, None for legacy mode, or () if invalid."""
  home = Path.home()
  desktop = home / ".codex"
  override = os.environ.get("CODEX_HOME")
  if override:
    try:
      if Path(override).expanduser().resolve() != desktop.resolve():
        return None
    except (OSError, RuntimeError):
      return None
  config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
  path = config / "agent-kit" / "codex-accounts.json"
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
      if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return ()
      data = json.load(stream)
  except (FileNotFoundError, NotADirectoryError):
    return None
  except (OSError, ValueError, RecursionError):
    return ()
  if (not isinstance(data, dict) or type(data.get("version")) is not int
      or data["version"] != 1 or not isinstance(data.get("accounts"), dict)):
    return ()
  accounts = []
  for label, entry in data["accounts"].items():
    if (not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", label)
        or len(label) > 24
        or label in {"all", "list", "login", "logout", "status", "use"}
        or not isinstance(entry, dict)
        or entry.get("role") not in ("legacy-desktop", "lane")
        or type(entry.get("run")) is not bool):
      return ()
    role = entry["role"]
    path = desktop if role == "legacy-desktop" else home / ".codex-accounts" / label
    accounts.append(CodexHome(label, role, entry["run"], path))
  desktops = [account for account in accounts if account.role == "legacy-desktop"]
  if len(desktops) != 1:
    return ()
  lanes = sorted(account for account in accounts if account.role == "lane")
  return (*desktops, *lanes)


def unavailable_codex_home(code, message, attempted=None):
  return {
    "provider_id": "openai", "service_id": "codex", "display_name": "Codex",
    "refresh": {
      "status": "failed" if attempted or code == "codex_inventory_invalid"
      else "not_attempted",
      "attempted_at": attempted, "last_success_at": None,
      "error": {"code": code, "message": message},
    },
    "data_status": "unavailable", "warnings": [], "limits": [], "account": None,
  }


def cached_codex_home(document, home):
  source = document.get("services" if home.role == "legacy-desktop"
                        else "codex_homes")
  key = "codex" if home.role == "legacy-desktop" else home.label
  service = source.get(key) if isinstance(source, dict) else None
  if isinstance(service, dict):
    registration = codex_home_registration(service)
    if (registration.get("label"), registration.get("role")) == (
        home.label, home.role):
      return service
  return None


def reconcile_codex_homes(document, inventory):
  """Project current registrations over cached observations."""
  services = document["services"]
  if inventory is None:
    if "codex_homes" in document:
      services.pop("codex", None)
      document.pop("codex_homes", None)
      document.pop("codex_home_history", None)
    return document

  saved = {home.label: cached_codex_home(document, home) for home in inventory}
  document["codex_homes"] = lanes = {}
  document["codex_accounts"] = {}
  history = document.get("codex_home_history")
  if isinstance(history, dict):
    document["codex_home_history"] = {
      home.label: history[home.label] for home in inventory
      if home.label in history and saved[home.label] is not None
    }
  if not inventory:
    services["codex"] = unavailable_codex_home(
      "codex_inventory_invalid", "Codex account inventory is invalid or unreadable")
  for home in inventory:
    service = saved[home.label] or unavailable_codex_home(
      "codex_home_unchecked", "This Codex home has no cached reading")
    service = {**service, "registration": home.registration()}
    if home.role == "legacy-desktop":
      services["codex"] = service
    else:
      lanes[home.label] = service
  return document


def codex_lane_services(document):
  homes = document.get("codex_homes")
  if isinstance(homes, dict):
    yield from (service for service in homes.values() if isinstance(service, dict))


def codex_home_registration(service):
  registration = service.get("registration")
  if isinstance(registration, dict) and isinstance(registration.get("label"), str):
    if re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", registration["label"]):
      return registration
  return {}


def parse_timestamp(value):
  if not isinstance(value, str):
    return None
  try:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
  except ValueError:
    return None
  return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def alternate_accounts(document, service_id, cache_name):
  if service_id == "codex" and "codex_homes" in document:
    return []
  services = document.get('services')
  services = services if isinstance(services, dict) else {}
  cache = document.get(cache_name)
  if service_id not in services or not isinstance(cache, dict):
    return []
  active_service = services.get(service_id)
  active_service = active_service if isinstance(active_service, dict) else {}
  active = active_service.get("account")
  active_key = active.get("key") if isinstance(active, dict) else None
  provider_checks = {}
  if service_id == "codex":
    candidates = list(cache.items()) + [(active_key, active_service)]
    for candidate_key, candidate in candidates:
      if not isinstance(candidate, dict) or not candidate.get("limits"):
        continue
      identity = candidate.get("account") or {}
      if (not isinstance(identity, dict)
          or identity.get("source") != "codex.account/rateLimits/read"
          or identity.get("key") != candidate_key
          or not isinstance(candidate_key, str)
          or not re.fullmatch(r"[0-9a-f]{64}", candidate_key)):
        continue
      label = str(identity.get("label") or "").strip().casefold()
      checked = parse_timestamp(identity.get("observed_at"))
      if label and checked and (
          label not in provider_checks or checked > provider_checks[label]):
        provider_checks[label] = checked
  result = []
  for key, service in cache.items():
    if not isinstance(service, dict) or key == active_key:
      continue
    account = service.get("account")
    if not isinstance(account, dict) or account.get("key") != key:
      continue
    if not service.get("limits"):
      continue
    # Presentation only: a later quota-bound identity supersedes this
    # login's legacy email snapshot, but never joins distinct quota IDs
    # or transfers burn/credit history between them.
    if account.get("source") == "codex.account/read":
      label = str(account.get("label") or "").strip().casefold()
      checked = parse_timestamp(account.get("observed_at"))
      newer = provider_checks.get(label)
      if checked and newer and newer > checked:
        continue
    result.append(service)
  return result
