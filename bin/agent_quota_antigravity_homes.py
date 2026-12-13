"""Registered Antigravity observations, included by agent-quota."""

AGY_HOME_TIMEOUT = 30


def registered_agy():
  if antigravity_source() in (None, "cli", "statusline"):
    return agy_auth.agy_inventory()


def write_agy_deadlines(path, deadlines):
  # The default home is not a cache directory. Preserve its permissions.
  agy_auth.regular(path, private=True)
  atomic_cache_file(path, deadlines)


def agy_unavailable(code, source="cli"):
  service = unavailable_service(
    "google", "antigravity", "Antigravity", code,
    "Antigravity home unavailable", utc_now())
  service.update(account=None, identity_status="unverified", source_mode=source)
  return service


def agy_verified(home):
  deadline = time.monotonic() + AGY_HOME_TIMEOUT
  with agy_auth.session(home, deadline) as (exe, env, fds, key):
    def dispatch(command):
      args = ["usage", "--json"] if command == "usage" else agy_print_args(command)
      # Leave time for the mandatory second identity check.
      until = deadline - 5
      if command == "credits":
        until = min(until, time.monotonic() + 12)
      output = agy_auth.run([exe, *home.prefix, *args], env, fds, until)
      return agy_response(output.decode("utf-8"), command)

    before = agy_auth.signed_in(exe, home, env, fds, deadline)
    buckets, error = agy_probe(home.deadlines, key, exe, "usage",
                               agy_usage_result, None, dispatch=dispatch)
    if error:
      return agy_unavailable(error["code"])
    observed = utc_now()
    service = agy_service(buckets, False, "agy.usage", observed, observed)
    if home.credits:
      service["credits"] = []
      try:
        credit, _ = agy_probe(home.deadlines, key, exe, "credits",
                              lambda data: agy_credit(data, utc_now()),
                              None, dispatch=dispatch)
        if credit:
          service["credits"].append(credit)
      except (OSError, agy_auth.Refused):
        pass
    after = agy_auth.signed_in(exe, home, env, fds, deadline)
    if before.casefold() != after.casefold():
      return agy_unavailable("agy_identity_changed")
    agy_auth.environment(home, env)
    service["account"] = {
      "key": agy_auth.account_key(before), "label": before, "plan": "unknown",
      "source": "agy.login.status", "observed_at": iso_utc(observed)}
    service["identity_status"] = "verified"
    return service


def agy_read(home):
  mode = antigravity_source()
  default = home.role == "default"
  if not home.run:
    return agy_unavailable("agy_disabled", mode if default and mode else "cli")
  status = None
  if default and mode != "cli":
    status = agy_statusline_service(utc_now())
    if mode == "statusline":
      return status or agy_unavailable("agy_statusline_missing", mode)
    if status and status["limits"][0]["last_observation"]["freshness"] == "fresh":
      return status
  try:
    reading = agy_verified(home)
  except agy_auth.Refused as exc:
    reading = agy_unavailable(str(exc))
  except (OSError, subprocess.SubprocessError, RuntimeError):
    reading = agy_unavailable("agy_home_error")
  if status and not reading["limits"]:
    status["warnings"].append(reading["refresh"]["error"])
    return last_known_reading(reading, status)
  return reading


def agy_history(current, prior):
  now = utc_now()
  if (prior and current["source_mode"] != prior.get("source_mode")
      and antigravity_source() is not None):
    prior = None
  if not current["limits"]:
    if prior and prior.get("limits"):
      mode = current["source_mode"]
      current = last_known_reading(current, prior)
      current["source_mode"] = mode
    return reevaluate_service(current, now)
  previous = (prior or {}).get("account") or {}
  account = current["account"]
  if (account["key"], account["plan"]) != (
      previous.get("key"), previous.get("plan")):
    prior = None
  for item in current["limits"]:
    if item["bucket"]["id"] == "3p":
      item["bucket"]["name"] = "C/G"
  return reevaluate_service(merge_history(current, prior, now), now)


def collect_agy_homes(args, path, options):
  if args.provider not in ("all", "antigravity"):
    return None, {}
  inventory = registered_agy()
  if not inventory:
    return None, {}
  old = load_registered_cache(path, "antigravity") if path is not None else {}
  services = {}
  seen = set()
  with ThreadPoolExecutor(max_workers=min(len(inventory), 16)) as pool:
    for home, reading in zip(inventory, pool.map(agy_read, inventory)):
      prior = agy_auth.cached_service(old, home)
      service = agy_history(reading, prior)
      if home.role == "default":
        # Keep the legacy report readable without the companion.
        options["agy_reading"] = copy.deepcopy(service)
      if service.get("limits") and not service.get("last_known"):
        key = service["account"]["key"]
        if key in seen:
          service.update(limits=[], data_status="unavailable", credits=[],
                         binding_limit_id=None)
          service["warnings"].append(warning(
            "agy_duplicate_identity", "Duplicate Antigravity sign-in"))
        seen.add(key)
      service["registration"] = home.registration()
      services[home.label] = service
  if path is not None:
    write_cache(registered_cache_path(path, "antigravity"),
                {"schema_version": 1, "homes": services})
  return inventory, services


def cached_agy_report(report, path):
  inventory = registered_agy()
  if not inventory:
    return
  now = utc_now()
  homes = agy_auth.cached_homes(path, inventory)
  for label, service in homes.items():
    if label == inventory[0].label and not antigravity_source_matches(service):
      service = agy_unavailable("agy_source_changed", antigravity_source())
      service["registration"] = inventory[0].registration()
    homes[label] = reevaluate_service(service, now)
  reconcile_homes(report, inventory, homes, "antigravity")
