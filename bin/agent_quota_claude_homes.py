"""Registered Claude collection, included by agent-quota."""
from concurrent.futures import ThreadPoolExecutor


def registered_probe(home, args, previous):
  deadline = time.monotonic() + args.claude_timeout
  try:
    with (claude_auth.lock_home(home) as run,
          claude_auth.lock_home(home, deadline=deadline) as refresh):
      def options():
        env = claude_auth.environment(home, os.environ, Path.cwd())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
          raise claude_auth.Refused("claude_home_timeout")
        return remaining, {"env": env, "pass_fds": (run, refresh)}

      return get_claude(home.state, args.claude_bin, args.claude_timeout,
                        previous, home=home, options=options)
  except (OSError, claude_auth.Refused) as exc:
    code = str(exc) if isinstance(exc, claude_auth.Refused) else "claude_home_error"
    return unavailable_service("anthropic", "claude_code", "Claude Code",
                               code, "Claude home unavailable.", utc_now())


def claude_reading(reading, previous):
  now = utc_now()
  if reading["refresh"]["status"] == "failed" or not reading["limits"]:
    if previous and previous.get("limits"):
      return reevaluate_service(last_known_reading(reading, previous), now)
    reading.update(data_status="unavailable", limits=[])
    return reading
  account = reading["account"]
  prior = (previous or {}).get("account") or {}
  if (account["key"], account["plan"]) != (prior.get("key"), prior.get("plan")):
    previous = None
  return reevaluate_service(merge_history(reading, previous, now), now)


def collect_claude_homes(args, path, options):
  inventory = claude_auth.claude_inventory(getattr(args, "custom_claude", False))
  if not inventory:
    return None, {}
  old = load_registered_cache(path, "claude") if path is not None else {}
  if args.provider not in ("all", "claude"):
    return inventory, old

  def probe(home):
    prior = cached_home(old, home)
    return home, registered_probe(home, args, prior), prior

  homes = {}
  with ThreadPoolExecutor(max_workers=min(len(inventory), 16)) as pool:
    for home, reading, prior in pool.map(probe, inventory):
      if home.role == "default":
        options["claude_reading"] = copy.deepcopy(reading)
      service = claude_reading(reading, prior)
      service["registration"] = home.registration()
      homes[home.label] = service
  if path is not None:
    write_cache(registered_cache_path(path, "claude"),
                {"schema_version": 1, "homes": homes})
  return inventory, homes
