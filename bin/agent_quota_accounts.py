"""Account registration and eligible alternate snapshots for quota readers."""
from datetime import datetime, timezone
from functools import cache
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import NamedTuple


class Home(NamedTuple):
  label: str
  role: str
  run: bool
  path: Path

  def registration(self):
    return {"label": self.label, "role": self.role, "run": self.run}


def codex_inventory():
  """Return desktop first, or None for legacy mode."""
  accounts = _read_codex_inventory()
  if accounts == ():
    _warn_invalid_inventory()
    return None
  return accounts


def inventory_hint(provider):
  # Print a portable command without disclosing paths or account data.
  return ('Check that it is valid version 1 JSON and inspect permissions with '
          'ls -ld "${XDG_CONFIG_HOME:-$HOME/.config}/agent-kit/'
          f'{provider}-accounts.json"')


@cache
def _warn_invalid_inventory():
  print("Warning: invalid or unreadable inventory. Using single-home Codex "
        "quota.", inventory_hint("codex"), file=sys.stderr)


def _read_codex_inventory():
  home = Path.home()
  desktop = home / ".codex"
  override = os.environ.get("CODEX_HOME")
  if override:
    try:
      if Path(override).expanduser().resolve() != desktop.resolve():
        return None
    except (OSError, RuntimeError):
      return None
  return read_inventory("codex", "legacy-desktop")


def distinct_keys(pairs):
  data = dict(pairs)
  if len(data) != len(pairs):
    raise ValueError("duplicate inventory key")
  return data


def read_inventory(provider, primary, descriptor=Home, *, home=None):
  base = Path.home()
  home = home or base
  desktop = home / (".gemini" if provider == "agy" else "." + provider)
  config = Path(os.environ.get("XDG_CONFIG_HOME") or base / ".config")
  path = config / "agent-kit" / f"{provider}-accounts.json"
  try:
    flags = os.O_RDONLY | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_NOFOLLOW if provider == "agy" else 0))
    with os.fdopen(fd, "rb") as stream:
      info = os.fstat(stream.fileno())
      if not stat.S_ISREG(info.st_mode):
        return ()
      if provider == "agy" and (info.st_uid != os.getuid() or info.st_mode & 0o022
                                or info.st_nlink != 1):
        return ()
      data = json.load(stream, object_pairs_hook=(
        distinct_keys if provider == "agy" else None))
  except (FileNotFoundError, NotADirectoryError):
    return () if path.is_symlink() else None
  except (OSError, ValueError, RecursionError):
    return ()
  if (not isinstance(data, dict) or type(data.get("version")) is not int
      or data["version"] != 1 or not isinstance(data.get("accounts"), dict)):
    return ()
  if provider == "agy" and set(data) != {"accounts", "version"}:
    return ()
  accounts = []
  for label, entry in data["accounts"].items():
    if (not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", label)
        or len(label) > 24
        or label in {"all", "list", "login", "logout", "status", "use"}
        or not isinstance(entry, dict)
        or entry.get("role") not in (primary, "lane")
        or type(entry.get("run")) is not bool):
      return ()
    role = entry["role"]
    path = desktop if role == primary else home / f".{provider}-accounts" / label
    if provider == "agy":
      if (type(entry.get("credits", False)) is not bool or label == "trust"
          or set(entry) - {"role", "run", "email", "credits"}):
        return ()
      accounts.append(descriptor(label, role, entry["run"], path,
                                 entry.get("credits", role == primary)))
    else:
      accounts.append(descriptor(label, role, entry["run"], path))
  desktops = [account for account in accounts if account.role == primary]
  if len(desktops) != 1:
    return ()
  lanes = sorted((a for a in accounts if a.role == "lane"),
                 key=lambda a: a.label)
  return (*desktops, *lanes)


def unavailable_codex_home(code, message, attempted=None):
  return {
    "provider_id": "openai", "service_id": "codex", "display_name": "Codex",
    "refresh": {
      "status": "failed" if attempted else "not_attempted",
      "attempted_at": attempted, "last_success_at": None,
      "error": {"code": code, "message": message},
    },
    "data_status": "unavailable", "warnings": [], "limits": [], "account": None,
  }


def registered_cache_path(report_path, provider="codex"):
  return report_path.with_name(report_path.name + f".{provider}-homes-v1.json")


def load_registered_cache(report_path, provider="codex"):
  try:
    document = json.loads(registered_cache_path(report_path, provider).read_text(
      encoding="utf-8"))
  except (OSError, ValueError):
    return {}
  if (not isinstance(document, dict) or document.get("schema_version") != 1
      or not isinstance(document.get("homes"), dict)):
    return {}
  return {label: service for label, service in document["homes"].items()
          if isinstance(service, dict)}


def cached_home(homes, home):
  service = homes.get(home.label)
  if isinstance(service, dict):
    registration = home_registration(service)
    if (registration.get("label"), registration.get("role")) == (
        home.label, home.role):
      return service
  return None


def reconcile_homes(document, inventory, homes, provider="codex"):
  """Project current registrations over cached observations."""
  if inventory is None:
    return document
  sid = "claude_code" if provider == "claude" else provider
  services = document.setdefault("services", {})
  document[provider + "_homes"] = lanes = {}
  if provider != "antigravity":
    document[provider + "_accounts"] = {}
  for home in inventory:
    service = cached_home(homes, home)
    if not service or service.get("service_id") != sid:
      service = unavailable_codex_home(
        provider + "_home_unchecked", "This home has no cached reading")
      if provider == "claude":
        service.update(provider_id="anthropic", service_id=sid,
                       display_name="Claude Code")
      elif provider == "antigravity":
        service.update(provider_id="google", service_id=sid,
                       display_name="Antigravity", source_mode="cli")
    service = {**service, "registration": home.registration()}
    if home.role == "lane":
      lanes[home.label] = service
    else:
      services[sid] = service
  return document


def lane_services(document, provider="codex"):
  homes = document.get(provider + "_homes")
  if isinstance(homes, dict):
    yield from (service for service in homes.values() if isinstance(service, dict))


def home_registration(service):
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
  if ((service_id == "codex" and "codex_homes" in document)
      or (service_id == "claude_code" and "claude_homes" in document)):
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


def unique_abbreviations(names):
  """Each name as the shortest "start…end" that matches no other name.

  The end is empty unless the start alone matches another name, as with
  "dev" and "dev2" ("d…2"). Read as a pattern, an abbreviation matches only
  its own name. Matching ignores case. A name stays whole when no
  abbreviation is shorter, including when it duplicates another.
  """
  folded = [name.casefold() for name in names]
  shortened = []
  for index, name in enumerate(folded):
    others = folded[:index] + folded[index + 1:]
    original = names[index]
    chosen = original

    def unique(head, tail):
      start, end = name[:head], name[len(name) - tail:]
      return not any(
        len(other) >= head + tail and other.startswith(start)
        and other.endswith(end) for other in others)

    # The shortest abbreviation wins; at equal length, the shorter end.
    for size in range(2, len(name)):
      fit = next(((size - 1 - tail, tail) for tail in range(size - 1)
                  if unique(size - 1 - tail, tail)), None)
      if fit is not None:
        head, tail = fit
        chosen = f"{original[:head]}…{original[len(original) - tail:]}"
        break
    shortened.append(chosen)
  return shortened


def account_identity(service):
  """The account's identity (its email), or None when it is unknown."""
  account = service.get("account") if isinstance(service, dict) else None
  label = account.get("label") if isinstance(account, dict) else None
  if isinstance(label, str) and label.strip():
    return label.strip()
  return None


def registered_homes(document, provider="codex"):
  """(service, registration) for every registered home, primary first."""
  services = document.get("services")
  services = services if isinstance(services, dict) else {}
  sid = "claude_code" if provider == "claude" else provider
  candidates = (services.get(sid), *lane_services(document, provider))
  homes = [(service, home_registration(service))
           for service in candidates if isinstance(service, dict)]
  return [(service, registration) for service, registration in homes
          if registration]


def home_identities(document, provider="codex"):
  """Identity per registered home label: its account identity, or its label
  when the identity is unknown or shared with another home, since neither
  can tell homes apart."""
  homes = registered_homes(document, provider)
  identities = [account_identity(service) for service, _ in homes]
  folded = [value.casefold() if value else None for value in identities]
  return {registration["label"]:
          value if value and folded.count(value.casefold()) == 1
          else registration["label"]
          for value, (_, registration) in zip(identities, homes)}


def home_names(document, provider="codex"):
  """Display name per registered home label: the shortest abbreviation of
  its identity (see home_identities), or "" when only one exists."""
  identities = home_identities(document, provider)
  if len(identities) < 2:
    return dict.fromkeys(identities, "")
  names = dict(zip(identities, unique_abbreviations(list(identities.values()))))
  if provider == "antigravity":
    return {label: label if "@" in name else name
            for label, name in names.items()}
  return names


def account_names(identities):
  """Short name per identity (case-folded key) among one service's accounts.

  Pass every known account, the active one first, with None for an account
  whose identity is unknown. Names are only useful to tell accounts apart,
  so a service with a single account gets none.
  """
  distinct, seen = [], set()
  for value in identities:
    if value is None or value.casefold() not in seen:
      distinct.append(value)
      seen.add(value.casefold() if value else None)
  if len(distinct) < 2:
    return {}
  known = [value for value in distinct if value is not None]
  return {value.casefold(): name
          for value, name in zip(known, unique_abbreviations(known))}
