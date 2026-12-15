"""Antigravity observations. Included by agent-quota, like its views."""

import selectors
import agent_agy_auth as agy_auth
from agent_agy_auth import pinned_agy
from collections.abc import Callable

AGY_FRESH_SECONDS = 300
AGY_MAX_INPUT = 128 * 1024
AGY_PROBE_RETRY = timedelta(hours=1)
AGY_PROBE_CACHE_ENTRIES = 16
AGY_RECENT_SNAPSHOTS = 32
AGY_GROUPS = {"gemini": "Gemini", "3p": "Claude/GPT"}
AGY_WINDOWS = {"weekly": 7 * 86400, "5h": 5 * 3600}
AGY_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def agy_executable() -> str:
  return os.environ.get("AGY_BIN", "agy")


def antigravity_source() -> str | None:
  return os.environ.get("AGENT_QUOTA_ANTIGRAVITY_SOURCE")


def antigravity_source_matches(service: Any) -> bool:
  mode = service.get("source_mode") if isinstance(service, dict) else None
  return mode in ("cli", "statusline") and antigravity_source() in (None, mode)


def visible_antigravity(document: dict[str, Any], provider: str) -> dict[str, Any]:
  if provider not in ("antigravity", "all") or antigravity_source() not in (
      None, "cli", "statusline"):
    document.pop("antigravity_homes", None)
  services = document.get("services", {})
  service = services.get("antigravity")
  if not isinstance(service, dict):
    return document
  if provider in ("all", "antigravity") and antigravity_source_matches(service):
    return document
  if provider == "antigravity" and service.get("source_mode") is None:
    return document  # Keep the explicit provider's disabled-source diagnostic.
  return dict(document, services={name: value for name, value in services.items()
                                  if name != "antigravity"})


def antigravity_enabled(previous_services: dict[str, Any]) -> bool:
  source = antigravity_source()
  if source is not None:
    return source in ("cli", "statusline")
  if agy_auth.agy_inventory() or statusline_cache_path().is_file():
    return True
  previous = previous_services.get("antigravity")
  return (isinstance(previous, dict) and previous.get("source_mode") == "cli"
          and shutil.which(agy_executable()) is not None)


def agy_run(executable: str, arguments: list[str], timeout: int) -> str:
  argv = [executable, *arguments]
  deadline = time.monotonic() + timeout
  output = bytearray()
  with subprocess.Popen(
    argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL, cwd=tempfile.gettempdir(),
    env=dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="true",
             AGENT_KIT_HOOKS="off"),
  ) as process:
    try:
      with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
          remaining = deadline - time.monotonic()
          if remaining <= 0 or not selector.select(remaining):
            raise subprocess.TimeoutExpired(argv, timeout)
          chunk = os.read(process.stdout.fileno(), AGY_MAX_INPUT + 1 - len(output))
          if not chunk:
            break
          output.extend(chunk)
          if len(output) > AGY_MAX_INPUT:
            raise ValueError("Antigravity CLI output exceeded the limit")
      if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
        raise ValueError("Antigravity CLI failed")
    finally:
      if process.returncode is None:
        process.kill()
  return output.decode("utf-8")


def agy_command(executable: str, command: str) -> dict[str, Any]:
  return agy_response(agy_run(executable, agy_print_args(command), 15), command)


def agy_print_args(command):
  return [
    "--log-file", os.devnull, "--settings", '{"disableSlashCommands":false}',
    "-p", f"/{command}", "--print-timeout", "10s", "--output-format", "json",
  ]


def agy_response(output, command):
  raw = json.loads(output, parse_float=Decimal if command == "usage" else float)
  response = raw.get("command") if isinstance(raw, dict) else None
  usage = raw.get("usage") if isinstance(raw, dict) else None
  if (not isinstance(response, dict) or response.get("name") != command
      or raw.get("status") != "SUCCESS" or type(raw.get("num_turns")) is not int
      or raw["num_turns"] != 0 or not isinstance(usage, dict)
      or type(usage.get("total_tokens")) is not int or usage["total_tokens"] != 0
      or not isinstance(response.get("data"), dict)):
    raise ValueError("Unexpected Antigravity CLI response")
  return response["data"]


def agy_bucket_reset(raw: Any) -> datetime | None:
  """Reject fractional resets that could be mistaken for the epoch."""
  if isinstance(raw, str) and re.fullmatch(r"\d+(?:\.\d+)?", raw.strip()):
    raw = Decimal(raw.strip())
  if type(raw) in (int, float, Decimal):
    reset = parse_timestamp(float(raw) if type(raw) is Decimal else raw)
    fractional_epoch = 0 < raw < 1 or (reset == AGY_EPOCH and raw != 0)
  else:
    reset = parse_timestamp(raw)
    # Datetime ignores ISO fractional digits beyond its microsecond precision.
    fractional_epoch = (
      reset is not None and reset.replace(microsecond=0) == AGY_EPOCH
      and (reset != AGY_EPOCH or re.search(r"[.,][0-9]*[1-9]", raw))
    )
  if fractional_epoch:
    raise ValueError("Antigravity quota reset is a fractional epoch")
  return reset


def agy_buckets(
  records: list[tuple[Any, Any]], *, require_window: bool = False,
) -> tuple[list[dict], bool]:
  """Keep only the measured fields for the recognized model group windows."""
  buckets = {}
  seen = set()
  partial = False
  for native_id, record in records:
    if not isinstance(native_id, str) or not isinstance(record, dict):
      partial = True
      continue
    group, _, window = native_id.rpartition("-")
    if group not in AGY_GROUPS or window not in AGY_WINDOWS:
      partial = True
      continue
    if native_id in seen:
      buckets.pop(native_id, None)
      partial = True
      continue
    seen.add(native_id)
    if record.get("window", None if require_window else window) != window:
      partial = True
      continue
    if record.get("disabled") is True:
      continue
    fraction = record.get("remaining_fraction")
    if (type(fraction) not in (int, float, Decimal)
        or (type(fraction) is Decimal and not fraction.is_finite())
        or not 0 <= fraction <= 1):
      partial = True
      continue
    raw_reset = record.get("reset_time")
    try:
      reset = agy_bucket_reset(raw_reset)
    except (ValueError, InvalidOperation):
      partial = True
      continue
    if raw_reset is not None and reset is None:
      partial = True
    # Print mode marks an unused allowance with the epoch; `usage --json`
    # gives a whole remaining fraction and no reset at all.
    not_started = reset == AGY_EPOCH or (raw_reset is None and fraction == 1)
    if not_started and fraction != 1:
      partial = True
      continue
    buckets[native_id] = {
      "group": group, "window": window,
      "remaining_fraction": float(fraction) + 0.0,
      "reset_time": iso_utc(reset) if reset is not None else None,
      "window_not_started": not_started,
    }
  return list(buckets.values()), partial


def agy_usage(data: dict[str, Any]) -> tuple[list[dict], bool]:
  groups = data.get("groups")
  if not isinstance(groups, list):
    return [], True
  records = []
  partial = False
  for group in groups:
    buckets = group.get("buckets") if isinstance(group, dict) else None
    if not isinstance(buckets, list):
      partial = True
      continue
    for item in buckets:
      records.append((item.get("id"), item) if isinstance(item, dict)
                     else (None, None))
  result, invalid = agy_buckets(records, require_window=True)
  return result, partial or invalid


def agy_usage_result(data: dict[str, Any]) -> list[dict] | None:
  buckets, partial = agy_usage(data)
  return buckets if buckets and not partial else None


def agy_service(buckets: list[dict], partial: bool, source: str,
                observed: datetime, now: datetime) -> dict[str, Any]:
  service = base_service("google", "antigravity", "Antigravity", now)
  service["account"] = None
  service["identity_status"] = "unverified"
  service["source_mode"] = "statusline" if source == "agy.statusLine" else "cli"
  service["refresh"] = refresh_record(
    "succeeded" if buckets else "failed", now, observed if buckets else None,
    None if buckets else {"code": "antigravity_quota_unavailable",
                          "message": "No recognized Antigravity quota windows"},
  )
  service["data_status"] = (
    ("partial" if partial else "complete") if buckets else "unavailable"
  )
  if partial:
    service["warnings"].append(warning(
      "antigravity_invalid_window", "Some Antigravity quota windows were ignored"))
  for item in buckets:
    group, window = item["group"], item["window"]
    not_started = item["window_not_started"]
    reset = None if not_started else parse_timestamp(item["reset_time"])
    observation = make_observation(
      (1 - item["remaining_fraction"]) * 100,
      observed, reset, AGY_FRESH_SECONDS,
      source, "documented" if source == "agy.statusLine" else "undocumented",
      now,
    )
    if not_started:
      observation["window_not_started"] = True
    service["limits"].append({
      "limit_id": f"antigravity:{group}:{window}",
      "bucket": {
        "id": group, "name": AGY_GROUPS[group], "scope_kind": "provider_defined",
      },
      "window": {"label": window, "duration_seconds": AGY_WINDOWS[window]},
      "non_additive": True, "availability": None,
      "last_observation": observation,
    })
  return service


def agy_credit(data: dict[str, Any], observed: datetime) -> dict | None:
  raw = data.get("remaining_credits")
  if type(raw) not in (int, float):
    return None
  balance = str(raw)
  if credit_balance(balance) is None:
    return None
  return {
    "bucket": {"id": "antigravity", "name": "Antigravity",
               "scope_kind": "account"},
    "balance": balance, "observed_at": iso_utc(observed),
    "fresh_until": iso_utc(observed + timedelta(seconds=AGY_FRESH_SECONDS)),
    "has_credits": raw > 0, "unlimited": None,
    "source": {"id": "agy.print.credits", "documentation_status": "undocumented"},
  }


def statusline_cache_path() -> Path:
  return default_cache_path().with_name("antigravity-statusline-v1.json")


def agy_statusline(payload: Any) -> dict[str, Any] | None:
  if not isinstance(payload, dict) or payload.get("product") != "antigravity":
    return None
  if payload.get("agent_state") in ("authenticating", "initializing", "error"):
    return None
  email = payload.get("email")
  quota = payload.get("quota")
  if (not isinstance(email, str) or not isinstance(quota, dict)
      or re.fullmatch(r"[A-Za-z0-9.!%_+~-]{1,128}@"
                      r"[A-Za-z0-9.-]{1,128}", email) is None):
    return None
  buckets, partial = agy_buckets(list(quota.items()))
  if not buckets:
    return None
  plan = payload.get("plan_tier")
  return {
    "product": "antigravity", "email": email,
    "plan_tier": plan if isinstance(plan, str)
    and re.fullmatch(r"[A-Za-z0-9 ._-]{1,64}", plan) else None,
    "quota": {
      f'{b["group"]}-{b["window"]}': {
        "remaining_fraction": b["remaining_fraction"], "reset_time": b["reset_time"],
      } for b in buckets
    },
    "partial": partial or payload.get("partial") is True,
  }


def read_agy_cache(path: Path) -> dict[str, Any] | None:
  try:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
      meta = os.fstat(stream.fileno())
      if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
          or meta.st_mode & 0o077):
        return None
      raw = stream.read(AGY_MAX_INPUT + 1)
    if len(raw) <= AGY_MAX_INPUT:
      value = json.loads(raw)
      if isinstance(value, dict):
        return value
  except (OSError, ValueError, RecursionError):
    pass
  return None


def record_antigravity_statusline(stream: Any) -> None:
  if os.environ.get("AGENT_QUOTA_ANTIGRAVITY_SOURCE") not in (None, "statusline"):
    return
  if agy_auth.FORCE in os.environ:
    return
  raw = stream.read(AGY_MAX_INPUT + 1)
  try:
    if len(raw) > AGY_MAX_INPUT:
      return
    data = json.loads(raw, parse_float=Decimal)
    observed = agy_statusline(data)
    if observed and agy_auth.agy_inventory():
      path = data.get("transcript_path")
      root = (agy_auth.real_home() / ".gemini").resolve()
      if (not isinstance(path, str) or not Path(path).is_absolute()
          or root not in Path(path).resolve().parents):
        return
  except (OSError, RuntimeError, ValueError, InvalidOperation):
    return
  if observed is None:
    return
  path = statusline_cache_path()
  with cache_lock(path) as acquired:
    if acquired:
      previous = read_agy_cache(path) or {}
      if previous.get("observation") == observed:
        return
      raw_seen = previous.get("recent_snapshots")
      recent = raw_seen if isinstance(raw_seen, dict) else {}
      quota_evidence = [observed["email"].casefold(), observed["quota"]]
      fingerprint = hashlib.sha256(json.dumps(
        quota_evidence, sort_keys=True, separators=(",", ":"),
      ).encode()).hexdigest()
      now = utc_now()
      original = parse_timestamp(recent.pop(fingerprint, None))
      observed_at = iso_utc(original if original is not None
                            and original <= now else now)
      recent[fingerprint] = observed_at
      write_cache(path, {
        "observed_at": observed_at, "observation": observed,
        "recent_snapshots": dict(list(recent.items())[-AGY_RECENT_SNAPSHOTS:]),
      })


def agy_statusline_service(started: datetime) -> dict[str, Any] | None:
  saved = read_agy_cache(statusline_cache_path()) or {}
  observation = agy_statusline(saved.get("observation"))
  observed = parse_timestamp(saved.get("observed_at"))
  if observation is None or observed is None or observed > started:
    return None
  buckets, invalid = agy_buckets(list(observation["quota"].items()))
  service = agy_service(
    buckets, observation["partial"] or invalid, "agy.statusLine", observed,
    started,
  )
  email = observation["email"]
  key = hashlib.sha256(("antigravity:" + email.casefold()).encode()).hexdigest()
  service["account"] = {
    "key": key, "label": email, "plan": observation["plan_tier"] or "unknown",
    "source": "agy.statusLine", "observed_at": iso_utc(observed),
  }
  service["identity_status"] = "last_observed"
  service["refresh"] = refresh_record("not_needed", None, observed)
  return service


def get_antigravity(*, now: datetime | None = None,
                    executable: str | None = None) -> dict[str, Any]:
  started = now or utc_now()
  source = antigravity_source()
  mode = "cli" if source is None else source

  def unavailable(code: str, message: str) -> dict[str, Any]:
    service = unavailable_service(
      "google", "antigravity", "Antigravity", code, message, started,
    )
    service["account"] = None
    service["identity_status"] = "unverified"
    service["source_mode"] = mode if mode in ("cli", "statusline") else None
    return service

  if mode not in ("cli", "statusline"):
    return unavailable("antigravity_source_disabled",
                       "Antigravity quota source is disabled or invalid")
  statusline = agy_statusline_service(started) if source != "cli" else None
  if source == "statusline":
    return statusline or unavailable(
      "antigravity_statusline_missing", "No usable Antigravity statusLine observation",
    )
  if statusline:
    observation = statusline["limits"][0]["last_observation"]
    if observation["freshness"] == "fresh":
      return statusline

  service = get_headless_agy(executable, started, now, unavailable)
  if statusline and not service["limits"]:
    statusline["warnings"].append(service["refresh"]["error"])
    return statusline
  return service


def get_headless_agy(executable, started, now, unavailable) -> dict[str, Any]:
  executable = executable if executable is not None else agy_executable()
  located = shutil.which(executable)
  if located is None:
    return unavailable("antigravity_cli_missing", "Antigravity CLI is unavailable")
  try:
    with pinned_agy(located) as pinned:
      return collect_headless_agy(pinned, started, now, unavailable)
  except OSError:
    return unavailable("antigravity_cli_pin_failed",
                       "Unable to pin Antigravity CLI for a safe quota query")


def collect_headless_agy(executable: str, started: datetime, now: datetime | None,
                         unavailable) -> dict[str, Any]:
  path = default_cache_path().with_name("antigravity-probe-deadlines-v1.json")
  binary = os.stat(executable)
  identity = ":".join(map(str, (binary.st_dev, binary.st_ino, binary.st_size,
                               binary.st_mtime_ns)))
  try:
    with cache_lock(path) as acquired:
      if not acquired:
        return unavailable("antigravity_usage_busy",
                           "Antigravity quota query is already running")
      buckets, problem = agy_probe(
        path, identity, executable, "usage", agy_usage_result, now,
      )
      if problem is not None:
        return unavailable(problem["code"], problem["message"])
      observed = now or utc_now()
      service = agy_service(buckets, False, "agy.print.usage", observed, started)
      service["credits"] = []
      try:
        credit, _ = agy_probe(
          path, identity, executable, "credits",
          lambda data: agy_credit(data, now or utc_now()), now,
        )
        if credit is not None:
          service["credits"].append(credit)
      except OSError:
        pass  # A credit probe cache failure leaves the quota usable.
      return service
  except OSError:
    return unavailable("antigravity_usage_cache_failed",
                       "Unable to use the Antigravity quota probe cache")


def agy_probe(
  path: Path, identity: str, executable: str, command: str,
  validate: Callable[[dict[str, Any]], Any], now: datetime | None,
  *, dispatch=None,
) -> tuple[Any, dict[str, str] | None]:
  checked = now or utc_now()
  key = f"{command}:{identity}"
  deadlines = read_agy_cache(path) or {}
  retry_at = parse_timestamp(deadlines.pop(key, None))
  next_retry = checked + AGY_PROBE_RETRY
  if retry_at is not None and checked < retry_at <= next_retry:
    return None, warning(
      f"antigravity_{command}_failed",
      f"Antigravity /{command} skipped after a previous probe",
    )

  # Print mode can send unknown commands to a model. Persist the cooldown
  # before launch so a crash or failed cache replacement leaves it in force.
  pending = dict(deadlines)
  pending[key] = iso_utc(next_retry)
  save = write_cache if dispatch is None else write_agy_deadlines
  save(path, dict(list(pending.items())[-AGY_PROBE_CACHE_ENTRIES:]))
  try:
    result = validate(dispatch(command) if dispatch else
                      agy_command(executable, command))
  except (OSError, ValueError, InvalidOperation, RecursionError,
          subprocess.SubprocessError):
    result = None
  if result is None:
    return None, warning(f"antigravity_{command}_failed",
                         f"Antigravity /{command} query failed")

  try:
    save(path, deadlines)
  except OSError:
    pass  # Keep the valid result and let the recorded deadline expire.
  return result, None
