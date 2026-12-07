"""Registered Codex collection, included by agent-quota."""

import signal
import stat


class CodexHomeError(Exception):
  def __init__(self, code, message):
    super().__init__(message)
    self.code = code


def credential_stamp(info):
  return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
          info.st_ctime_ns)


def private_lane_fd(name, directory):
  fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
               dir_fd=directory)
  info = os.fstat(fd)
  if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
      or info.st_uid != os.getuid() or info.st_nlink != 1):
    os.close(fd)
    raise OSError("Unexpected Codex lane file type or permissions")
  return fd


def lane_credentials(home, *, read_tokens):
  """Take a shared lock only for local reads. Never create or wait for it."""
  flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  with ExitStack() as stack:
    root = os.open(home.path.parent, flags)
    stack.callback(os.close, root)
    directory = os.open(home.label, flags, dir_fd=root)
    stack.callback(os.close, directory)
    lock = private_lane_fd(".agent-kit.lock", directory)
    stack.callback(os.close, lock)
    try:
      fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
      raise CodexHomeError("codex_home_busy", "Codex home is locked") from None
    auth_fd = private_lane_fd("auth.json", directory)
    with os.fdopen(auth_fd, "rb") as auth:
      stamp = credential_stamp(os.fstat(auth.fileno()))
      if not read_tokens:
        return stamp
      # Read only the supported file-backed ChatGPT format.
      raw = auth.read(256 * 1024)
      if credential_stamp(os.fstat(auth.fileno())) != stamp:
        raise CodexHomeError("codex_home_changed", "Codex credentials changed")
  data = json.loads(raw)
  tokens = data.get("tokens") if isinstance(data, dict) else None
  if (not isinstance(tokens, dict)
      or data.get("auth_mode") not in (None, "chatgpt")
      or not isinstance(data.get("last_refresh"), str)
      or not all(isinstance(tokens.get(key), str) and tokens[key]
                 for key in ("id_token", "access_token", "account_id"))):
    raise OSError("Unsupported Codex lane credentials")
  # Preserve the provider account and access token. An empty refresh token
  # satisfies Codex's auth.json schema without granting token renewal.
  return stamp, {
    "auth_mode": "chatgpt",
    "tokens": {key: tokens[key] for key in (
      "id_token", "access_token", "account_id")} | {"refresh_token": ""},
    "last_refresh": data["last_refresh"],
  }


@contextmanager
def cleanup_probe_on_signal():
  if threading.current_thread() is not threading.main_thread():
    yield
    return

  def stop(signum, _frame):
    raise SystemExit(128 + signum)

  signals = (signal.SIGTERM, signal.SIGHUP)
  previous = {sig: signal.signal(sig, stop) for sig in signals}
  try:
    yield
  finally:
    for sig, handler in previous.items():
      signal.signal(sig, handler)


def codex_probe_command(binary, home, isolated):
  command = [binary, "app-server"]
  if home is None:
    return command, None, None
  if not isolated:
    return command, {**os.environ, "CODEX_HOME": str(home)}, None
  command[0] = os.path.abspath(shutil.which(binary) or binary)
  command.extend(("-c", 'cli_auth_credentials_store="file"',
                  "-c", f"sqlite_home={json.dumps(str(home))}",
                  "-c", f"log_dir={json.dumps(str(home))}"))
  env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TZ")
         if key in os.environ}
  for key in ("HOME", "CODEX_HOME", "TMPDIR", "XDG_CONFIG_HOME",
              "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
    env[key] = str(home)
  return command, env, home


def probe_registered_codex(home, timeout, codex_bin, now):
  if home.role == "legacy-desktop":
    return get_codex(timeout, codex_bin, now=now, home=home.path)
  try:
    stamp, credentials = lane_credentials(home, read_tokens=True)
    parent = default_cache_path().parent
    resolved = parent.resolve()
    if any(os.path.lexists(path / ".git")
           for path in (resolved, *resolved.parents)):
      raise OSError("Quota credential snapshots require a cache outside Git")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o022):
      raise OSError("Unsafe quota cache directory")
    with cleanup_probe_on_signal():
      with tempfile.TemporaryDirectory(
          prefix=".codex-quota-", dir=resolved) as path:
        scratch = Path(path).resolve()
        fd = os.open(scratch / "auth.json",
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
          os.fchmod(stream.fileno(), 0o600)
          json.dump(credentials, stream)
        service = get_codex(timeout, codex_bin, now=now, home=scratch,
                            isolated=True)
    if lane_credentials(home, read_tokens=False) != stamp:
      raise CodexHomeError("codex_home_changed", "Codex credentials changed")
    return service
  except CodexHomeError as error:
    return unavailable_codex_home(error.code, str(error), iso_utc(now))
  except (OSError, ValueError, RecursionError):
    return unavailable_codex_home(
      "codex_home_unavailable", "Codex lane credentials or probe unavailable",
      iso_utc(now))


def registered_history(previous, homes):
  """Slot-specific archives, with quota-ID-only migration for the desktop."""
  saved = (previous or {}).get("codex_home_history")
  if isinstance(saved, dict):
    return {home.label: dict(saved[home.label]) for home in homes
            if isinstance(saved.get(home.label), dict)
            and cached_codex_home(previous, home) is not None}
  desktop = next((home for home in homes if home.role == "legacy-desktop"), None)
  if desktop is None or "codex_homes" in (previous or {}):
    return {}
  legacy = account_cache(previous, "codex", "codex_accounts")
  return {desktop.label: {
    key: {name: service[name] for name in ("account", "limits", "credits")
          if name in service}
    for key, service in legacy.items()
    if service["account"].get("source") == "codex.account/rateLimits/read"
  }}


def last_known_codex(current, previous):
  if not previous.get("limits"):
    return current
  # An unverified login cannot inherit history or count as usable quota.
  # Preserve the previous reading for presentation, explicitly as historical.
  result = copy.deepcopy(previous)
  result.update(refresh=current["refresh"], data_status="unavailable",
                last_known=True)
  result["refresh"]["last_success_at"] = previous.get("refresh", {}).get(
    "last_success_at")
  for item in result["limits"]:
    observation = item.get("last_observation") if isinstance(item, dict) else None
    if isinstance(observation, dict):
      observation["last_known"] = True
  for item in result.get("credits", []):
    if isinstance(item, dict):
      item["last_known"] = True
  usage = result.get("token_usage")
  if isinstance(usage, dict):
    usage["last_known"] = True
  return result


def collect_registered_codex(document, inventory, previous, timeout, binary,
                            now, *, refresh):
  """Collect one identity-bound stream of readings per registered home."""
  if not inventory:
    return document
  history = registered_history(previous, inventory)
  document["codex_home_history"] = history
  if not refresh:
    return document
  for home in inventory:
    desktop = home.role == "legacy-desktop"
    slots = document["services"] if desktop else document["codex_homes"]
    slot = "codex" if desktop else home.label
    service = probe_registered_codex(home, timeout, binary, now)
    checked = now or utc_now()
    archive = history.setdefault(home.label, {})
    service = merge_codex_snapshot(service, archive, checked, checked)
    if service.get("limits"):
      account = service.get("account") or {}
      if account.get("key"):
        archive[account["key"]] = copy.deepcopy(service)
        history[home.label] = bounded_codex_archive(archive)
    else:
      service = last_known_codex(service, slots[slot])
    service["registration"] = home.registration()
    slots[slot] = reevaluate_service(service, checked)
  return document


def merge_codex_snapshot(codex, accounts, started, checked):
  account = codex.get("account") or {}
  # Once retained evidence identifies this login by a quota-bound ID,
  # downgrading to an email key must not resurrect its legacy history.
  if account.get("key") and account.get("source") == "codex.account/read":
    label = account["label"].strip().casefold()
    provider_known = any(
      isinstance(saved.get("account"), dict)
      and saved["account"].get("key") == key
      and isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)
      and saved["account"].get("source") == "codex.account/rateLimits/read"
      and str(saved["account"].get("label", "")).strip().casefold() == label
      for key, saved in accounts.items())
    if provider_known:
      account["key"] = None
      if codex.get("limits"):
        codex["data_status"] = "partial"
      codex["warnings"].append(warning(
        "codex_identity_downgrade",
        "Quota-bound identity was observed for this login; current "
        "identity is incomplete, so history reuse is disabled.",
      ))
  prior = accounts.get(account.get("key"))
  if prior and (prior.get("account") or {}).get("plan") != account.get("plan"):
    prior = None
  codex = merge_history(codex, prior, started)
  codex = merge_credit_history(
    codex, prior, checked,
  )
  codex = retain_last_good(
    codex,
    prior,
    now=checked,
  )
  return codex


def bounded_codex_archive(accounts):
  return dict(sorted(
    accounts.items(),
    key=lambda item: item[1]["account"].get("observed_at", ""),
    reverse=True,
  )[:8])
