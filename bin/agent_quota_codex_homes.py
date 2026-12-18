"""Registered Codex collection, included by agent-quota."""

import signal
import stat

LANE_PARALLEL = 4  # registered Codex lanes read at once
# Provider reads run in worker threads, which an interrupt does not reach,
# and lane workers in their own sessions, which the terminal's signal does
# not reach. When a refresh is interrupted the waiting thread sets
# READ_STOP: Codex RPCs stop at it, and lane workers are killed. It is
# set only while a refresh runs, and cleared when the last one ends, so a
# stop never outlives the reads it was for.
LANE_WORKERS = set()
LANE_WORKERS_LOCK = threading.Lock()
READ_STOP = threading.Event()
REFRESHES = 0  # refreshes running; guarded by LANE_WORKERS_LOCK


def stop_reads():
  """Stop the provider reads of this process's running refreshes."""
  with LANE_WORKERS_LOCK:
    if REFRESHES:
      READ_STOP.set()
    workers = list(LANE_WORKERS)
  for worker in workers:
    try:
      os.killpg(worker.pid, signal.SIGKILL)
    except ProcessLookupError:
      pass


LANE_RPC_WORKER = """
import json
import runpy
import sys

script, binary, timeout = sys.argv[1:]
rpc = runpy.run_path(script)["codex_rpc"]
print(json.dumps(rpc(float(timeout), binary, snapshot=True)))
"""


def read_lane_snapshot(home, timeout, codex_bin):
  """Bound the entire RPC worker, including its app-server pipe cleanup."""
  budget = min(timeout, 30.0) if timeout > 0 else 0.0
  deadline = time.monotonic() + budget
  if READ_STOP.is_set():
    raise KeyboardInterrupt
  command = [sys.executable, "-c", LANE_RPC_WORKER,
             str(Path(__file__).resolve()), codex_bin, str(budget)]
  worker = subprocess.Popen(
    command, env={**os.environ, "CODEX_HOME": str(home.path)},
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    start_new_session=True)
  with LANE_WORKERS_LOCK:
    LANE_WORKERS.add(worker)
    stopping = READ_STOP.is_set()
  try:
    if stopping:
      raise KeyboardInterrupt
    payload, _ = worker.communicate(timeout=max(0, deadline - time.monotonic()))
    if time.monotonic() >= deadline:
      raise subprocess.TimeoutExpired(command, budget)
  except BaseException:
    # The app-server and its children share the worker's process group.
    # Signal the group even if the leader has already exited.
    try:
      os.killpg(worker.pid, signal.SIGKILL)
    except ProcessLookupError:
      pass
    try:
      worker.wait(timeout=5)
    except subprocess.TimeoutExpired:
      pass
    raise
  finally:
    with LANE_WORKERS_LOCK:
      LANE_WORKERS.discard(worker)
    worker.stdout.close()
  if worker.returncode:
    raise RuntimeError("Codex lane RPC worker failed")
  return payload


def probe_registered_codex(home, timeout, codex_bin):
  """Read in place while sharing the launcher's existing lane lock."""
  flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  try:
    with ExitStack() as stack:
      root = os.open(home.path.parent, flags)
      stack.callback(os.close, root)
      directory = os.open(home.label, flags, dir_fd=root)
      stack.callback(os.close, directory)
      lock = os.open(".agent-kit.lock", os.O_RDONLY | os.O_NOFOLLOW
                     | os.O_NONBLOCK, dir_fd=directory)
      stack.callback(os.close, lock)
      info = os.fstat(lock)
      if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
          or info.st_uid != os.getuid() or info.st_nlink != 1):
        raise OSError("Unexpected Codex lane lock type or permissions")
      try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
      except BlockingIOError:
        return unavailable_codex_home(
          "codex_home_busy", "Codex home is locked", iso_utc())
      payload = read_lane_snapshot(home, timeout, codex_bin)
    snapshot = json.loads(payload)
    if not isinstance(snapshot, dict):
      raise ValueError("Missing Codex snapshot")
  except subprocess.TimeoutExpired:
    return unavailable_codex_home(
      "codex_home_timeout", "Codex lane reading exceeded its deadline", iso_utc())
  except OSError:
    return unavailable_codex_home(
      "codex_home_unavailable", "Codex lane home or lock unavailable", iso_utc())
  except (RuntimeError, ValueError):
    return unavailable_codex_home(
      "codex_refresh_failed", "Codex quota unavailable", iso_utc())
  return get_codex(timeout, codex_bin, snapshot=snapshot)


def registered_identity(service):
  account = service.get("account") if isinstance(service, dict) else None
  if not isinstance(account, dict) or not account.get("key"):
    return None
  return (account["key"], *actual_login(account), account["source"])


def registered_codex_reading(reading, previous, now):
  current = copy.deepcopy(reading)
  error = current["refresh"].get("error")
  if error and error["code"] == "codex_refresh_failed":
    error["message"] = "Codex quota unavailable"
  usage = current.get("token_usage")
  if isinstance(usage, dict) and usage.get("error"):
    usage["error"] = "Codex token activity unavailable"

  identity = registered_identity(current)
  prior_identity = registered_identity(previous)
  if current["refresh"]["status"] == "failed" or not current["limits"]:
    # The quota endpoint can fail before it reports its quota-bound ID.
    # Retain the old reading for display until a verified switch is seen.
    account = current.get("account") or {}
    same_login = previous and actual_login(account) == actual_login(
      previous.get("account"))
    same_quota = (not identity or identity == prior_identity
                  or identity[-1] == "codex.account/read")
    if previous and previous.get("limits") and (
        not account or (same_login and same_quota)):
      current = last_known_reading(current, previous)
    else:
      current["limits"] = []
      current["data_status"] = "unavailable"
      current.pop("credits", None)
      current.pop("token_usage", None)
    return reevaluate_service(current, now)

  prior = previous if identity and identity == prior_identity else None
  # A downgraded reading drops its key, so carry the quota-bound identity
  # forward; otherwise the next ID-less read would rejoin email history.
  bound = None
  if prior_identity and prior_identity[-1] == "codex.account/rateLimits/read":
    bound = prior_identity
  elif previous and isinstance(previous.get("account"), dict):
    sticky = previous["account"].get("quota_bound_identity")
    bound = tuple(sticky) if isinstance(sticky, list) else None
  if (identity and identity[-1] == "codex.account/read" and bound
      and identity[1:3] == bound[1:3]):
    prior = None
    current["account"]["key"] = None
    current["account"]["quota_bound_identity"] = list(bound)
    current["data_status"] = "partial"
    current["warnings"].append(warning(
      "codex_identity_downgrade",
      "Quota-bound identity was observed for this login; current "
      "identity is incomplete, so history reuse is disabled.",
    ))
  current = merge_history(current, prior, now)
  current = merge_credit_history(current, prior, now)
  return reevaluate_service(current, now)


def actual_login(account):
  if account:
    return (account["label"], account["plan"])
  return None


def last_known_reading(current, previous):
  """Keep timestamps and history, and mark the previous observation stale."""
  result = copy.deepcopy(previous)
  result.update(refresh=current["refresh"], data_status="unavailable",
                last_known=True)
  result["refresh"]["last_success_at"] = previous["refresh"]["last_success_at"]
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


def refresh_quota_report(args, path=None, previous=None):
  """Publish the legacy report and registered observations independently.

  Each provider waits on its own CLI, so all of them are read at once.
  """
  global REFRESHES
  with LANE_WORKERS_LOCK:
    REFRESHES += 1
  try:
    return collect_quota_report(args, path, previous)
  finally:
    with LANE_WORKERS_LOCK:
      REFRESHES -= 1
      if not REFRESHES:
        READ_STOP.clear()


def collect_quota_report(args, path, previous):
  inventory = codex_inventory()
  collecting = inventory is not None and args.provider in {"all", "codex"}
  homes = load_registered_cache(path) if inventory and path is not None else {}
  options = {}
  lanes = inventory[1:] if collecting else []
  pool = ThreadPoolExecutor(max_workers=3)
  lane_pool = ThreadPoolExecutor(max_workers=LANE_PARALLEL)
  try:
    claude_job = pool.submit(collect_claude_homes, args, path, options)
    agy_job = pool.submit(collect_agy_homes, args, path, options)
    if collecting:
      desktop_job = pool.submit(get_codex, args.timeout, args.codex_bin,
                                home=inventory[0].path)
    lane_jobs = [lane_pool.submit(probe_registered_codex, home, args.timeout,
                                  args.codex_bin) for home in lanes]
    claude, claude_lanes = claude_job.result()
    agy, agy_homes = agy_job.result()
    if collecting:
      reading = desktop_job.result()
      options["codex_reading"] = reading
    lane_readings = [job.result() for job in lane_jobs]
  except BaseException:
    # Cancel queued reads through the pools, which know every job even
    # when the interrupt lands while lanes are still being submitted.
    pool.shutdown(wait=False, cancel_futures=True)
    lane_pool.shutdown(wait=False, cancel_futures=True)
    stop_reads()
    raise
  finally:
    pool.shutdown()
    lane_pool.shutdown()
  legacy = build_document(
    args.provider, Path(args.claude_file).expanduser(), args.claude_bin,
    args.claude_timeout, args.codex_bin, args.timeout, previous, **options)
  if path is not None:
    write_cache(path, legacy)

  if collecting:
    old_homes, homes = homes, {}
    for home, current in zip(inventory, [reading, *lane_readings]):
      service = registered_codex_reading(
        current, cached_home(old_homes, home), utc_now())
      service["registration"] = home.registration()
      homes[home.label] = service
    if path is not None:
      write_cache(registered_cache_path(path), {"schema_version": 1, "homes": homes})
    legacy["generated_at"] = iso_utc()
  reconcile_homes(legacy, agy, agy_homes, "antigravity")
  reconcile_homes(legacy, inventory, homes)
  return reconcile_homes(legacy, claude, claude_lanes, "claude")


def cached_quota_report(path, previous, args=None):
  report = reevaluate_document(previous)
  cached_agy_report(report, path)
  for provider, inventory in (
      ("codex", codex_inventory()),
      ("claude", claude_auth.claude_inventory(getattr(args, "custom_claude", False))),
  ):
    if inventory:
      generated = parse_timestamp(report.get("generated_at")) or utc_now()
      homes = load_registered_cache(path, provider)
      homes = {label: reevaluate_service(service, generated)
               for label, service in homes.items()}
      reconcile_homes(report, inventory, homes, provider)
  return report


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
