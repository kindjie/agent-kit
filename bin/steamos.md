# steamos

Share and inspect SteamOS devices, such as a Steam Deck or a Steam
Machine, from agents and people working on the same machine. It talks to
each device over ssh, with optional installation of Valve's helpers and
title uploads. Wake-on-LAN uses UDP broadcast and unicast.

```sh
steamos status                      # device facts and who holds it
steamos --device NAME status --json
steamos lease take 'deploy build 12' [--hours N]
steamos lease take 'timed run' --kind timing --wait 3600   # stand in line
steamos lease guard [--wait SECONDS] [-- COMMAND [ARGS...]]
steamos lease renew [--hours N]
steamos lease show | check | release
steamos lease break --reason 'why'
steamos devkit install              # Valve's helpers, at a pinned commit
steamos stage [--project PATH] [--json]  # local inventory verification
steamos build [--project PATH] [--dry-run] [--json]
steamos inhibit -- COMMAND [ARGS...] # run on the device with sleep blocked
steamos doctor [--project PATH] [--device NAME | --all] [--json]
steamos deploy [--project PATH] [--json] # versioned project publication
steamos deploy --rollback [--project PATH] [--json]
steamos deploy --abort-stale [--project PATH] [--json]
steamos deploy --list [--project PATH] [--json]  # read-only
steamos game list                   # installed Steam apps, no lease
steamos game uninstall APPID... [--dry-run] [--allow-unsynced]
steamos title register Demo1 ./build --start ./run.sh --arg=--verbose
steamos title launch Demo1 --json
steamos title list
steamos title remove Demo1
steamos logs [Demo1] [--since EPOCH] [--until EPOCH] [--lines N] [--json]
steamos capture [--out FILE]         # gamescope screenshot; Game Mode
steamos frametimes start | stop      # change MangoHud logging; lease needed
steamos frametimes pull [--out DIR] [--partial]  # newest session; no lease
steamos bench run [--pin-governor] [--require-power] [--cpus LIST] \
  [--perf-stat] [--thermals SECONDS_INTERVAL] [--out DIR] -- COMMAND [ARGS...]
steamos wake [--wait N]              # send magic packets, then wait for ssh
```

All commands accept `--device NAME`. All except `inhibit` accept `--json`
before the command or after its action. The usual exit codes are 0 for
success, 1 for refusal (including helper or Steam re-sync failure), 2 for
usage or configuration errors, 3 for an unreachable device or unusable
reply and 4 for benchmark command failure (including interruption).
A lost connection after a command starts has an
unknown effect; inspect the device before retrying.

## Setup

1. On the device, turn on Developer Mode and its devkit service.
2. Pair this computer, either with Valve's SteamOS Devkit Client or by
   any ssh key the device accepts. Devkit pairing needs the device in
   pairing mode first: **Settings > Developer > Pair new host**.
3. Describe your devices in `$XDG_CONFIG_HOME/agent-kit/steamos.json`
   (usually `~/.config/agent-kit/steamos.json`).

```json
{
  "default": "deck",
  "devices": {
    "deck": {"name": "steamdeck"},
    "box": {"address": "192.0.2.20", "name": "steammachine"}
  }
}
```

A device needs only `name`, its network name as the device advertises
it. With an `address`, that is tried first and the name (`NAME.local`)
is the fallback. Optional per device: `user` (default `deck`) and `key`
(default `~/.config/steamos-devkit/devkit_rsa`, the Devkit Client's key,
when that file exists; otherwise ssh's own configuration applies).
For a known battery-less desktop whose firmware exposes no system power
supplies, set `mains_only: true` on that device. This is an explicit hardware
assertion, not automatic detection from missing battery telemetry. The
fallback requires a readable power-supply directory with no system supplies;
reported batteries, offline supplies, and unreadable entries prevent it.
Peripheral supplies with `scope=Device` do not describe system power.
Status and benchmark JSON label this evidence as
`external_power_source: configured-mains-only`; an online AC/USB supply uses
`online-supply`. Missing evidence is `unknown`, never an implicit mains claim.
For wake, configure `mac` as six colon-separated hexadecimal bytes,
and optionally `broadcast` as an IPv4 address (default
`255.255.255.255`). On multi-homed hosts, set `broadcast` to the subnet
broadcast address: `255.255.255.255` leaves only via the primary interface.

```json
{"devices": {"box": {"name": "demo", "address": "192.0.2.20",
  "mac": "02:00:00:00:00:01", "broadcast": "192.0.2.255"}}}
```

## The lease

One lease per device, shared by every project, so agents and people do
not deploy over or benchmark against each other. It is advisory: it
protects only work that checks it. The lease is a directory in the
device's home created with one `mkdir`, so two takers cannot both
succeed, and the device's clock judges expiry.

- `take` succeeds when the lease is free or already yours (it then
  renews). An expired lease stays with its holder for a grace period,
  then the next `take` reclaims it and the device's
  `~/.agent-kit-steamos-lease.log` records that.
- `break` removes a lease someone else holds and records the reason in
  the same log.
- The holder is the `--holder ID` option (valid on every command) when
  given, then `STEAMOS_LEASE_HOLDER`, then `AGENT_ID`, then `holder` in the
  configuration, then `agent-id show` when agent-kit records are installed
  (skipped, with a notice, when several providers' session variables are
  set), then `user@host`. Environment beats the static configuration. An empty
  `--holder` is a usage error; a malformed `AGENT_ID` is refused. `AGENT_ID`
  is read directly, so it applies even with `STEAMOS_NO_AGENT_ID` set or
  `agent-id` absent, but only in the session that minted it (see
  `docs/records.md`). A subagent shares its parent's session, so it must
  pass `--holder` or `export AGENT_ID` in each shell call, or it acts as its
  parent. On macOS the host part is the stable local host name, which does
  not change with the network.

### Wait in line

`lease take PURPOSE --wait SECONDS` (at most a day) joins a line on the
device, oldest first, and returns when the lease is yours. It prints its
place on stderr whenever that changes. It asks the device every 10 seconds
when it is next and every 30 seconds otherwise; nothing stays running on the
device in between. At the time limit it exits 1; a call to the device already
under way may still finish. SIGHUP, SIGINT and SIGTERM
end it with 128 plus the signal number. Each of these removes its ticket,
and gives back a lease won in that moment. A client that vanishes leaves a
ticket that stops counting after 3 minutes without renewal. One that returns
from a short outage keeps its place; an outage of over 3 minutes ends the
wait with exit 3. If the connection is lost for good just as the lease is
granted, the lease stays until it expires, as with any `take`, so check
`lease show` after exit 3.

While another take waits, one without `--wait` is refused, even on a free
device, so that nobody jumps the line. A holder's own `take` and `renew`
work as always. Clients older than the line do not see it and can still
take a free lease ahead of it.

`lease guard --wait SECONDS -- COMMAND` stands in the same line. A guard
waits only for a timing lease that is held and for timings ahead of it. A
timing that joined later waits until the guard has started, and then for its
command to end, so builds get their turn. A guard that comes after a waiting
timing is behind it, so builds cannot hold it up for ever either. Guards with
no timing between them run at the same time. Shared leases and guards do not
wait for each other. While a shared lease is held, or a shared take is the
next in line, a guard can start before a waiting timing, which could not
start then anyway.

In clients of before this, a waiting guard has no place. It can start
together with the guard that is first in line, but later timings still pass
it. Their holder of a shared lease can still change it to timing before a
waiting guard.

### Timing and builds

`take --kind timing` is for a measurement that other load would spoil.
The default kind, `shared`, is for pictures, deploys and other work that a
build does not disturb. The kind stays through `renew` and a repeated `take`
until `take --kind` changes it. There is still one holder at a time,
whatever the kind.

`lease guard` is for builds and copies that hold no lease:

```sh
steamos lease guard                     # exit 0: nobody holds a timing lease
steamos lease guard -- rsync -a demo/ deck@device:demo/
steamos lease guard --wait 3600 -- \
  steamos inhibit -- cmake --build demo/build
```

- COMMAND runs on this host, without a shell. For a build on the device
  wrap `steamos inhibit`, as above.
- During a timing lease, `guard` exits 1 and names the holder and the end
  time. COMMAND does not run. A timing lease in its grace period still
  counts. With `--wait` COMMAND gets a place in the line and starts in its
  turn; without it, `guard` leaves no ticket and later timings pass it.
- While COMMAND runs, the device lists it by holder and program name, never
  its arguments. Its exit status is passed on, 128 plus the number for a
  signal; 126 or 127 means that it could not start. A refusal also exits 1,
  so read stderr to tell the two apart.
- Without COMMAND, `guard` only answers whether a timing lease is held and
  registers nothing, so prefer to pass the command.
- `take --kind timing` gets no lease while guarded commands run: it exits 1,
  or with `--wait` waits for them to end. Once it waits only for them, no
  guard behind it can start. Nor can the holder of a shared lease change it to
  timing before a guard that already waits has started.
- An expired timing lease cannot be renewed as such while guarded commands
  run. Clients older than the guard still can; `lease show` then lists both,
  and the guard warns on stderr.
- SIGHUP and SIGTERM are passed to COMMAND, and SIGINT unless stdin is a
  terminal, whose Ctrl-C reaches it directly. If the host or its connection is
  lost, the record stops counting after 3 minutes, although a build on the
  device may still run. Check for one before measuring.

`lease show` and `status` print `kind=`, the line and the guarded commands.
They mark a lease past its `--hours` and a guarded command that has run for
30 minutes as `OVERDUE`. That only tells; it ends nothing.
Their JSON has `kind` (only while a lease exists), `line` (`place`,
`holder`, `kind`, which is `guard` for a waiting command, `purpose`, `since`,
`id`) and `guarded` (`holder`,
`purpose`, `since`, `id`, `minutes`, `overdue`). A lease has `overdue` and
`overdue_minutes`. On the device these are small files in
`~/.agent-kit-steamos-line` and `~/.agent-kit-steamos-guards`, and a few
beside the record inside the lease directory.

### Policy

All optional:

```json
{
  "lease": {
    "hours": 4,
    "grace_minutes": 30,
    "prevent_sleep": true,
    "breakers": ["you@your-computer"],
    "legacy_locks": [".project-deck-lock"]
  }
}
```

`breakers` limits who may break a lease; when it is absent or empty,
anyone may. `legacy_locks` names lock paths, relative to the device's
home, that older project tools create; while one exists, `take` refuses
and `status` shows its record, so both kinds of lock are honoured until
those tools move to this lease.

`prevent_sleep` defaults to `true`. Taking, refreshing or renewing a lease
starts `systemd-inhibit --what=sleep:idle --mode=block` for the seconds left
until expiry, with `--who=agent-kit-steamos` and the holder in its reason.
This prevents an idle sleep and the PIN screen on waking from interrupting
display or performance work. Release, break and reclaim stop the user-unit
inhibitor before removing the lease; expiry ends its own `sleep`, with no
watcher or cleanup command needed. Without a lease, normal sleep policy
applies. Set `prevent_sleep` to `false` to opt out; a later take or renew
also stops an existing inhibitor when this option is disabled.

Use `steamos lease take 'reserved for a person' --allow-sleep` for a
reservation that should still permit sleep. It stores `allow_sleep=1`, stops
any existing inhibitor and starts none. Renew and same-holder reclaim keep
this choice; a different holder uses their own flag. If the unit remains
active or cannot be observed, the command warns and exits non-zero, leaving
the lease taken. `sleep_inhibited` is then true or null, respectively, and
false only after observing inactivity. `lease show --json` and the status
JSON lease object include `allow_sleep` for records storing the choice;
older records behave as false and retain their existing JSON fields.

The inhibitor runs in the transient user unit
`agent-kit-steamos-lease-inhibit`, started with `systemd-run --user --collect`.
The user manager keeps it outside the ssh session scope, so logind session
cleanup does not kill it when ssh closes. Take and renew stop the existing
unit before starting its replacement; release, break and reclaim use
`systemctl --user stop`. There are no PID files or PID signals.
Missing `systemd-run`, `systemd-inhibit` or a reachable user manager is
skipped without stderr warnings; output reports `inhibit=unavailable`.
Inhibition is best-effort: a startup or verification failure reports
`inhibit=failed` and a stderr warning, while take, refresh, renew and reclaim
still succeed with the written lease. Failed startup units are stopped.

`lease show --json` reports `sleep_inhibited`: `true` when
the unit reports active and `systemd-inhibit --list` contains the
`agent-kit-steamos` entry, `false` when absent, stopped, expired, disabled
or failed, and `null` when support is unavailable. `status --json` includes it under `lease`; text output
includes `inhibit=active|inactive|disabled|failed|unavailable`. Startup
verification waits 0.5 seconds before checking both the unit and logind
inhibitor table. For device validation, inspect
`systemd-inhibit --list` after ssh closes and after release or expiry.

## Keep one device command awake

When a project allows unleased builds on the device, run the build in the
foreground, guarded against a timing lease. For example, with a configured
build tree in the device user's home directory, run

```sh
steamos lease guard -- steamos inhibit -- cmake --build demo/build
```

`inhibit` neither checks nor changes the lease. It gives no exclusive access.
Use it for the remote command itself. `steamos build` still runs the project's
configured command locally.

The command runs in its own transient service under `systemd-run --user`.
Running `systemd-inhibit` directly over ssh can require interactive
authorization. The service blocks sleep and idle with `systemd-inhibit` for
the life of the command. It never falls back to running without inhibition.
The lease's sleep settings and status apply only to the separate lease unit.

Pass literal arguments after `--`. The device needs systemd 254 or newer
for `--expand-environment=no`. The command uses the user manager's environment
and gets no stdin. Output streams over ssh and the exit code comes from
the command or a failed startup. Exit 255 is indistinguishable from an ssh
failure and maps to 3. If the connection drops, the build may still be
running. Check the device before retrying.

## Status

`status` is read-only. It reports the SteamOS version, build and update
channel, the model, free space in the device home, power, whether
Valve's `devkit-utils` are present, and the lease. Devices may run
different SteamOS channels and versions; `status` reports each device's
rather than assuming one. Valve's `steamos-get-status` is not used,
because on a Steam Deck it also turns off wireless power management.
Inside a configured project, or with `--project PATH`, it also reports
`project.current`, `project.local_version`, retained versions and running
version/PID mappings. An invalid or absent local bundle reports
`local_version: null` and `stage_error`; device facts remain available.

## Project stage and deploy

For projects with a bundle inventory, use `stage` and `deploy` as the
recommended upload path. Keep `title register` for ad-hoc uploads; it
mirrors the whole title directory and must not be used on a title managed
by `deploy`. Benchmark-only projects use `steamos bench` and need no
project deployment configuration. The tess Deck flow uses `steamos bench`;
no project deploy config is supplied for it.

Put `steamos.json` at the repository root, separate from the machine's
device configuration under `$XDG_CONFIG_HOME/agent-kit/`. Commands find it
from cwd upward, stopping at the nearest Git checkout/worktree boundary.
`--project PATH` starts the same search from another directory. Nested
configs cannot override the repository root; exported source trees can
use the nearest config without a Git marker.

```json
{
  "title": "Demo1",
  "bundle": "build/bundle",
  "inventory": "bundle.json",
  "start": "run",
  "args": ["--verbose"],
  "runtime": "slr4",
  "keep_versions": 3,
  "runtime_files": ["noise-cache", "cache/*.bin"]
}
```

`title`, `bundle` and `start` are required. Title names contain only ASCII
letters and digits. `bundle` is relative to the project root; `inventory`
and `start` are relative to the bundle. Paths must be canonical, nonempty
relative paths without `..`, `.`, empty components, backslashes or control
characters. Config, bundle paths and bundle contents cannot be symlinks.
`args` is a literal string array without NUL (default `[]`); `runtime` is
`slr4` (default) or `none`; `keep_versions` is a positive integer (default
3). Unknown fields, duplicate JSON keys and incorrect types are refused.
`runtime_files` is an optional array (default `[]`) of safe relative paths
or simple globs (`*`, `?`, `[seq]`; no `**`). Globs match individual path
components; a matching directory covers its descendants. A pattern cannot
start with `*` or match an inventory member, the inventory file, or any
parent directory of one. For example, `cache/*.bin` matches direct `.bin`
files in `cache`; `cache` matches that whole directory. These declarations
allow unlisted regular files only when verifying an existing device version.
The result's `ignored_runtime_files` lists every skipped runtime path.
Symlinks and special files remain refused, including in runtime
paths. Local staging and new uploads remain strict. Runtime declarations do
not affect version IDs, retention or rollback selection.
No build is run and no checkout provenance is inferred by these commands.

### Build and doctor

An optional `build` section gives `steamos build` a literal argv command.
It runs from the project root without a shell. For example:

```json
{
  "build": {
    "command": ["tools/deck/build.sh"],
    "env": {"INPUT_DIR": "${PROJECT}/../input"},
    "requires": ["INPUT_DIR"],
    "outputs": ["build/bundle"]
  }
}
```

`steamos build` runs code chosen by the repository. The shell-string guard
checks configuration shape; it is not a security boundary for untrusted
repositories or build commands.

`env` values expand only `${PROJECT}` and `${HOME}`. `requires` names
environment variables whose resolved paths must exist. A missing path
reports its variable name and stops before the command runs. `outputs` is
an optional list of safe project-relative paths checked after the build.
Unknown fields, duplicate names, shell command strings, unsupported
expansions and invalid paths are refused. Machine-specific values may be
set or overridden in
`$XDG_CONFIG_HOME/agent-kit/steamos-projects/<title>.json`, with this form:

```json
{"build": {"env": {"INPUT_DIR": "${HOME}/private/input"}}}
```

Only `build.env` is accepted in the overlay. Keep private absolute paths
there rather than in a public project config. Build prints the resolved
environment, hiding values of names containing `TOKEN`, `SECRET`, `KEY`
or `PASSWORD`, and also `CREDENTIAL`, `PASS`, `PASSWD`, `AUTH`, `PAT`,
`COOKIE` and `CERT`. Values of at least eight characters are also hidden
in printed argv and build output. Shorter secret-named values produce a
warning because redacting them from output could hide unrelated text.
`--dry-run` prints the plan without running the command. A successful
build runs the same verification as `steamos stage` and prints its version.

`steamos doctor` is read-only. Without a device selector it checks local
tools and the selected project, so `doctor --project PATH` works offline;
without a project config it supports benchmark-only projects. `--device`
checks one configured device and `--all` checks each. It reports local
Python, ssh and rsync, plus Docker and its daemon when the build command
uses Docker. Project checks cover config, required inputs and stage status.
Device checks cover reachability, SteamOS build/channel, glibc compatibility
when local ELF tools can determine the bundle requirement, free space,
power, pinned devkit-utils, lease holder, sleep inhibition and the optional
bench governor helper. Unknown facts are warnings. It never changes a
device or prompts for sudo. A failed check gives exit 1; warnings alone
give exit 0. macOS reports the Python Local Network permission caveat.

The existing project build and doctor scripts remain in place. Review
retiring them only after both projects have run through the adapters and
their device and build results have been accepted.

The default inventory filename is `bundle.json`, containing:

```json
{"version": 1, "files": {"run": "<64 lowercase SHA256 hex digits>"}}
```

Version 1 also accepts an optional `required` extension: a nonempty array
of canonical file paths, each present in `files`. Build inventories using
that extension work directly, without adapters or format guessing. Other
inventory fields and versions are refused; `inventory_format` is not
needed or accepted for these compatible formats. The build remains
responsible for selecting and emitting all runtime inputs.

`stage` needs neither a device config nor a connection. It refuses an
empty inventory, missing or extra files, incorrect hashes, links and
special files. Only the inventory itself may be unlisted, and it cannot
list itself. `start` must be listed and executable. JSON reports `title`
and `version`; plain output is the version ID: the first 12 hex digits of
SHA256 over the **entire** inventory serialized as sorted-key JSON,
without whitespace (`separators=(',', ':')`, `ensure_ascii=True`, UTF-8).
Formatting and key order therefore do not change the ID; `required` does.

`deploy` needs your lease, rsync, and the configured pinned Valve helpers.
It validates the local bundle first and uses `steamos-prepare-upload` to
obtain exactly `~/devkit-game/NAME`. Only
`versions/<id>.partial/` receives rsync `--delete`. The same verifier checks
every uploaded hash, inventory contents, executable permission and extra
file on the device, then renames partial to `versions/<id>`. An existing
version is fully verified against the staged inventory and skips the copy.
A corrupt existing version is refused, never overwritten.

`current.new` is created as a relative symlink and atomically renamed over
`current`, which never disappears during replacement. The device rechecks
the lease and helper pin before mutation and immediately before publication.
The operation lock also excludes overlapping invocations by the same holder.
After publication the shortcut is registered with argv
`["./current/<start>", *args]` and the configured runtime. Exit-zero JSON
helper errors still fail. A failed switch never changes the prior shortcut.
A registration failure after the switch reports the published version
explicitly; current remains published for inspection, retry or rollback.

`deploys.log` records publication order as JSON lines (version, inventory,
start, device epoch and lease holder; older lines may lack the holder). The
record is written and synced before the atomic switch; failed ledger I/O or
replacement restores its prior length and leaves current untouched. Authority is
rechecked after the ledger sync. If restoring the log fails, the refusal
explicitly requires log inspection. Abrupt device loss can leave a recorded
intent whose switch did not finish; inspect both current and the log before
proceeding. Retention ignores logged versions whose directories are absent and
keeps the newest `keep_versions` distinct published IDs, current, and detected
running versions. Only logged, direct 12-hex version directories inside
`versions/` are pruned. Symlinks, other entries and external targets are
preserved; nested symlinks are not followed. Running versions are identified by
`/proc/<pid>/exe` paths below `versions/`; permissions or disappearing processes
can limit that observation.

`deploy --rollback` needs the lease and pin but no local bundle. It verifies
the previous retained version in `deploys.log`, atomically switches current,
and registers its recorded start with the current project's args/runtime.
Rollback records its action and history position; a second rollback walks
farther back through retained versions. `deploy --list` needs neither the
lease nor pinned helpers and does not mutate the device. JSON includes
`versions`, `current`, `running`
(version to PID array), `deploy_order`, `deploys` (each record's version,
device time, holder and any rollback action), `partials`, and lock details.

Before publication, failures clean up only the invocation's partial and lock;
current is preserved. A completed version can remain after a switch
refusal and will be verified/reused on retry. Pre-existing partials, locks and
`current.new` are refused and preserved for inspection. Lost transport may
prevent cleanup or hide a completed switch; a lost prepare reply still
triggers best-effort cleanup authorized by its invocation token. Inspect
`deploy --list`,
`deploys.log` and the named partial/lock before retrying. With an active
lease, `deploy --abort-stale` removes direct `versions/<12-hex>.partial`
directories and removes the deploy lock only after ten minutes when its
recorded lease holder is gone. A live or unknown lock is refused, and symlinks
are never followed. Never delete unknown leftovers or another title to bypass
a refusal. Retention errors after
publication are reported as warnings without undoing current.

Inventory-listed files in published directories must remain immutable.
Prefer generated caches and saves outside version directories. When a game
writes inside its version, declare those paths in `runtime_files` so repeat
verification (including rollback) tolerates them. Other unlisted files still
make verification fail. Retention removes whole old versions with their
runtime files; rollback preserves and verifies the selected version in place.

## Valve's device helpers

Valve's SteamOS Devkit Client keeps small helper scripts on each device
in `~/devkit-utils` (registering a title with Steam, launching it,
listing and deleting titles). `steamos devkit install` puts them there
without the Devkit Client: it fetches Valve's repository at a pinned
commit with `git`, which checks the content against that commit, keeps
it in `$XDG_CACHE_HOME/agent-kit/steamos-devkit/COMMIT` (usually under
`~/.cache`), and copies `client/devkit-utils` to the device with rsync,
replacing what was there, so it needs the lease and refuses a
`~/devkit-utils` that is a symlink. It records the commit in
`~/devkit-utils/.agent-kit-pin`, and `status` reports whether a device
has the pinned commit. Only the first install of a commit needs to reach
Valve's GitLab. To use another commit or a mirror:

```json
{"devkit": {"commit": "<40-character commit>", "source": "<git URL>"}}
```

Helper and title copies select a reachable SSH address before starting
rsync. A failed transfer stops without trying another address: it may
already have changed files at the selected destination.

Valve's `devkit_utils` logs each command it sends to Steam, including the
Steam session token, at DEBUG, and its helpers enable DEBUG. `steamos`
runs the helpers that can reach Steam (registration, `title list`,
`title launch` and `title remove`) through a device-side guard. The guard
buffers their output and, before ssh returns anything, replaces the exact
`~/.steam/steam.token` value (read before and after the helper) and the
rest of any line from `steam://devkit-1/`. Other output, including Steam errors, is
unchanged; a failure exits 1. If a token shorter than 8 bytes appears in a
stream, that stream is withheld with a notice and the helper result fails
closed, because a hidden diagnostic could indicate a Steam sync failure.
The Steam action may still have happened. The guard does not cover helpers
run by hand, Valve's Devkit Client, or Steam's own logs read by
`steamos logs`.

Facts found while proving this path, which these helpers do not check:

- A title's game ID must not contain `-`; Steam rejects it with only
  `missing/invalid arguments`.
- A title's output goes to the user journal (`journalctl --user`), not to
  a per-launch log file.
- Deleting a title makes Steam re-register every folder in
  `~/devkit-game` that has configuration files, so one invalid leftover
  makes that whole step fail.

## Installed Steam games

`steamos game list` reads the default library's manifests under
`~/.local/share/Steam/steamapps`. JSON includes app ID, name, install
directory, size in bytes and last played (Unix seconds, zero if unknown).
It can include tools and runtimes. Verify the IDs before uninstalling.

In Game Mode the Steam uninstall URL opens a controller prompt. To remove
games without that prompt, take the device lease and start with
`steamos game uninstall APPID... --dry-run`. This checks the whole batch
without stopping Steam or moving files. Both forms require an idle session.
The command checks the user's processes for Steam game IDs and launchers.

For each local Steam account it checks the per-app Cloud setting in
`7/remote/sharedconfig.vdf` and requires a nonempty app `remotecache.vdf`.
Each entry needs sync state 1 and a matching local SHA1. Paths are relative
to the recorded root in the account's remote directory, game install or
Proton profile (Documents, Saved Games, Local, LocalLow or Roaming).
Unknown roots, missing evidence and extra save-like files fail the check.
Inspect `cloud.errors` and `cloud.unlisted` in the JSON. Save detection is
heuristic and local records cannot confirm server contents. Use
`--allow-unsynced` only if losing unverified saves is acceptable, including
any inside the install directory. It overrides Cloud failures for the batch.

Omit `--dry-run` to request Steam shutdown. If the user's Steam process
doesn't exit within 60 seconds, nothing moves. The command renames only
the manifests and their `common` directories into a fresh
`steamapps/.uninstalled-*` folder on the same filesystem. It waits up to
60 seconds for Game Mode to restart Steam and checks again after three
seconds. It deletes the folder only with the lease still active, Steam
running and the original paths absent. It leaves `compatdata`, `shadercache`
and `userdata` alone. On failure inspect `refusal`, `holding`, `moved` and
`deleted` before retrying. If interrupted, compare the holding folder with
the live library and preserve both copies of any recreated files.

## Titles

Use `deploy` for configured projects; these commands remain for ad-hoc titles.

`title register NAME DIR --start PATH [--arg ARG ...]
[--runtime slr4|none]` uploads the contents of DIR and registers a Steam
shortcut using the pinned helpers. NAME accepts only ASCII letters and
digits; invalid names fail before any device call. `--start` is required,
must name a file inside DIR, and is passed as the first command argument
(for example `./run.sh`). Repeat `--arg` for each argument; use
`--arg=--flag` for values beginning with a dash. Arguments are preserved
as an array, not interpreted as a shell command.

The default runtime is Steam Linux Runtime 4 (`SteamLinuxRuntime_4`),
with Steam Play disabled. `--runtime none` clears the compatibility-tool
setting. Registration requires your lease and refuses invalid existing
title folders with sibling `<id>-argv.json` or `<id>-settings.json`
files, because they can break Steam re-sync. Nothing removes those
leftovers automatically. Symlinked title destinations are refused.
Re-registering mirrors DIR exactly with rsync `--delete` inside the prepared
`~/devkit-game/NAME/` directory; other titles and sibling files are preserved.

`title list` needs no lease. It reports Valve's title list and any invalid
leftovers; JSON contains `games` and `invalid_leftovers`.

`title launch NAME` requires your lease and Steam running in Game Mode.
It records `date +%s` on the device immediately before calling Valve's
launch RPC. JSON contains integer `device_time`, `launched`, `output`
and `stderr`, including when the RPC fails after the time was captured.
It also appends that epoch, NAME and holder (tab-separated) to
`~/.agent-kit-steamos-launches` before calling the RPC, including failed
launch attempts. If the record cannot be written, the launch is refused.
Use `steamos logs NAME` to read that device-clock window.

`title remove NAME` requires your lease and refuses named invalid leftovers
before deletion, just as registration does. It calls Valve's delete helper
for that title, then removes only its three sibling argv, env and settings
JSON files even when the helper exits non-zero. Other titles are preserved.
It reports Steam re-sync status (`steam_sync` in JSON); a sync failure
exits 1 even though the files were
removed. The helper exit code is the primary failure signal; its sync
warning is a secondary hint. It never resets Steam or requests deletion of
all titles.

`launch` and `remove` check the lease once at start. `register` re-checks
before each prepare, copy and shortcut-registration step.

All title commands require the device's recorded helper commit to match
the configured pin. If it does not, run `steamos devkit install` with the
lease before retrying.

## Logs

`logs [NAME] [--since EPOCH] [--until EPOCH] [--lines N]` is read-only
and needs no lease or Valve helpers. By default it starts at the last
recorded launch of NAME, or any title when NAME is omitted, and ends at
the device's current epoch. If there is no matching launch record, supply
`--since`. Epochs are integer seconds on the device clock; `--lines`
defaults to the last 200 lines (allowed range 1 to 1000000).

It reads `journalctl --user --since @A --until @B -o short-iso --no-pager`.
If journalctl is missing or fails, it reads
`~/.local/share/Steam/logs/console-linux.txt`, filtering its timestamped
entries and continuation lines to the window using the device's local
timezone. A working journal with no entries returns an empty result.
JSON is `{source, since, until, lines: [...]}`, with source `journalctl`
or `console-linux.txt`. NAME selects the time window; output may include
other titles and user services. Steam combines title stdout/stderr in
these sources; there are no per-launch log files.

## Capture

`capture [--out FILE]` requests a gamescope screenshot in Game Mode,
without a lease or Valve helpers. It uses Valve's `DISPLAY=:0 xprop`
protocol: `GAMESCOPECTRL_DEBUG_REQUEST_SCREENSHOT`, format `32c`, mode
`1` (baseplane). The property takes a numeric mode, not a filename;
gamescope creates a `/tmp/gamescope*.png` asynchronously. The command
preserves existing screenshots, waits up to 10 seconds for a newly
created complete PNG, then moves it into a private device temp directory.

It downloads with scp using the same key, ssh options and address fallback
as other commands, then removes its device temp file and directory,
including after a failed copy. If download and cleanup both fail, the
download error and exit code are preserved and cleanup is a stderr warning.
Downloads replace local output only after
a successful transfer. The default output is
`./steamos-capture-<device>-<UTC YYYYMMDDTHHMMSSZ>.png`; `--out` requires
an existing parent directory. JSON reports `device` and `output`.
Missing gamescope reports that Game Mode is required; xprop failures
and timeouts exit 1. Concurrent agent-kit captures are refused by a
short-lived capture lock, separate from the device lease, recording PID
and creation time. SIGHUP/SIGTERM exit through cleanup; a later capture
replaces a lock older than 60 seconds or whose PID is gone. A fresh live
lock is refused, and cleanup preserves a replacement lock. An uncatchable
interruption may leave a temp file: inspect before removing it; never
remove another capture's files or run broad gamescope cleanup.

## Unattended timed runs

Game Mode's session gamescope keeps Steam focused. A title started through
a Steam shortcut or `steamos title launch` may run behind it, so
`steamos capture` shows only the black Steam frame. That is not a reason to
ask for someone at the device. For world shots and timed runs, do this:

1. Under your device lease, launch the binary directly over ssh, not through
   a Steam shortcut or `title launch`.
2. Wrap it in a nested headless compositor:
   `gamescope --backend headless -w W -h H -W W -H H -- <exe> <args>`.
   A native window is clamped to the display size.
3. Start from a clean environment, under a timeout. Run this on the device
   as the desktop user, so `$HOME` and `$USER` are that user's:

   ```sh
   env -i HOME="$HOME" USER="$USER" PATH=/usr/bin:/bin LANG=C.UTF-8 \
     DISPLAY=:0 SDL_VIDEODRIVER=x11 STEAM_RUNTIME=1 \
     XDG_RUNTIME_DIR=/run/user/1000 XDG_CONFIG_HOME="$run/config" \
     SDL_AUDIODRIVER=dummy ENABLE_GAMESCOPE_WSI=0 \
     MESA_VK_WSI_PRESENT_MODE=immediate \
     timeout --kill-after=10s 10m gamescope --backend headless \
       -w W -h H -W W -H H -- "$exe" "$@" > "$run/run.log" 2>&1
   ```

4. Take the visibility proof and timings from the title's own capture and
   logs. `steamos capture` reads the session compositor, not the nested
   one.
5. Before trusting a run, check three things: the requested and effective
   window or output size match, the exit status is 0, and you have looked
   at one crop of the title's capture.

This measures uncapped CPU step times and callback intervals: there is no
MangoHud, and the present mode is immediate. It does not measure Game Mode
frame pacing. A player-facing Game Mode frametime still needs the title
focused by a person at the device; no focus-forcing option has been
verified.

## Frametimes

`frametimes start` and `frametimes stop` require your active device lease.
They run `mangohudctl set log_session true` or `false`, matching Valve's
PerfOverlay controls. They change logging only; MangoHud must already be
available on the device and attached to the running game. A successful
control command does not prove that the game produced frame data.

Frametime logging was verified on SteamOS 3.8.27 with the screen unlocked:
a vkcube run produced a 40 KB per-frame CSV plus its summary at about
60 fps. A device woken over the network shows its lock screen; unlock it
before visual or performance work.

`frametimes pull [--out DIR] [--partial]` needs no lease or Valve helpers.
Valve downloads `mangoapp_*.csv` from the device user's home; this command copies
the newest session to DIR (default: current directory), selected by the
latest modification time of either member. It copies both
`mangoapp_<stamp>.csv` and `mangoapp_<stamp>_summary.csv` when present,
even when their modification times differ. The base CSV is required; a
missing summary exits 1 with "logging may still be active; run frametimes
stop" before downloading. `--partial` explicitly allows a base-only session.
It ignores symlinks and unsafe names, preserves
device files, and refuses when no CSVs exist or the newest base is missing.
It creates DIR as needed and uses scp with the same ssh options/address
fallback. JSON gives
`device` and `files`; start/stop instead give `device` and `logging`.

```sh
steamos lease take 'Demo1 frametime check' --kind timing
steamos title launch Demo1 --json
steamos frametimes start
# Let the title run through the scenario being measured.
steamos frametimes stop
steamos frametimes pull --out ./frametimes
steamos logs Demo1 --lines 100 --json
steamos capture --out ./capture.png
steamos lease release
```

## Benchmarks

`bench run` requires your active device lease, using the same check as other
mutating commands. The lease already inhibits sleep; bench adds no inhibitor.
No Valve helpers are required. COMMAND runs on the device with stdin closed;
the caller supplies its executable, arguments and working-directory strategy.
The initial cwd is the ssh user's home. Paths and `~` in arguments are literal,
and COMMAND is sent as JSON over stdin and executed as argv, never spliced into
the remote shell command. Use an explicit executable wrapper if you need a
different cwd or environment.
Overlapping bench runs in the same device account are refused by a file lock,
released automatically when the device supervisor exits. The stable
`~/.agent-kit-steamos-bench/run.lock` file is retained; do not unlink it to
bypass an active run. This also prevents interleaved governor restoration
when a lease expires during a run.

- `--require-power` refuses unless the existing status power fields confirm
  an online `Mains` or `USB` supply, or the configured `mains_only` fallback
  described above applies. Unknown power also refuses.
- `--pin-governor` snapshots each CPU's governor and pins all to `performance`.
  It verifies `sudo -n` access to restore each saved value before pinning.
  Every cleanup path attempts every CPU's restoration and compares read-back,
  including partial pin failures, command failures, and device SIGINT,
  SIGTERM and SIGHUP. No password prompt, password storage or automatic sudoers
  installation is used. Without the flag, no sudo command runs.
- `--cpus LIST` wraps COMMAND with `taskset --cpu-list LIST`. Lists like `0,2-3`
  are allowed; malformed, reversed or overlapping ranges refuse before ssh.
  Offline or unavailable CPUs are rejected by taskset, with benchmark exit 4.
- `--perf-stat` wraps the command with `perf stat -x, -o perf-stat.csv --`.
  If perf is absent, the benchmark runs without it, with a warning and
  `perf_stat: false`. Perf permission failures return 4 and retain stderr.
- `--thermals N` samples readable hwmon temperature inputs and thermal zones
  every positive, finite N seconds, starting before COMMAND. `thermals.csv`
  contains device epoch, sensor path and temperature in millidegrees Celsius.
  A header-only CSV means no readable sensors, not a measured temperature.

The device supervisor receives a host heartbeat every half-second. EOF,
device signals or five seconds without a heartbeat stop COMMAND's process
group (TERM, then KILL after a bounded wait) before restoring governors.
A COMMAND that leaves its process group (for example with `setsid` or
`systemd-run`) survives a stop; manage such workloads separately.
Host SIGINT/SIGTERM/SIGHUP close the transport input and wait for the receipt.
After a dropped connection the device cleans up independently; the CLI returns
3, names the device run directory when available, and never reruns COMMAND at
a fallback address. Inspect the saved summary and current governors before
retrying or releasing the lease. SIGKILL of the supervisor, power loss and
device failure cannot run cleanup; no software trap can guarantee restoration
in those cases.

Runs remain in `~/.agent-kit-steamos-bench/run-<utc>-<unique-id>/` on the device.
A run directory is created only after acquiring the account's bench lock;
an overlapping refusal leaves no run directory. Under that lock, each new run
keeps the newest 20 run directories, including itself, and deletes older ones.
Only direct `run-*` directories beneath that root are eligible; symlinks and
other entries are preserved, and nested symlinks are never followed. Old runs
are ordered by directory modification time, with their name breaking ties.
`bench.keep_runs` configures a positive integer count. `stdout.log` and
`stderr.log` are each capped at 64 MiB, including a truncation note when output
exceeds the limit; excess output is drained and discarded.

```json
{"bench": {"keep_runs": 20,
  "governor_helper": "/etc/agent-kit/steamos-governor"}}
```

`bench.governor_helper` configures an absolute device path.
The tool copies run files with scp to `--out`, defaulting to
`./steamos-bench-<device>-<utc>`. The destination must be new and its parent
must exist; existing results are never overwritten. Device paths must be
absolute paths containing letters, digits, `.`, `_`, `-` and `/` for the
shared download mechanism. Device results are retained after download or a
transfer failure until later runs prune them; copy important results elsewhere.

`summary.json` records the exact argv, COMMAND exit status (null if refused
before launch), start/end device epochs, per-CPU governors before/during/after,
power before/after, enabled collectors and restoration status. Separate
governor and power JSON files, `stdout.log`, `stderr.log` and requested CSVs
are copied too. `--json` prints that summary plus device and local output
path. Interrupted commands use `128 + signal`; exec failures use 126/127.
The CLI maps nonzero COMMAND status to **4**, preserving the original status
in the summary, even if restoration also failed (inspect `restoration_ok`).
Setup or restoration errors return 1 when COMMAND did not run or succeeded.
A failed transfer returns 3 and can leave a partial local run.
These files establish run controls and outputs, not hardware performance
acceptance; inspect the workload, thermals and quiet-device conditions.

### Optional governor helper and sudoers rule

Pinning calls exactly:

```sh
sudo -n /etc/agent-kit/steamos-governor cpu0 performance
sudo -n /etc/agent-kit/steamos-governor cpu0 schedutil
```

CPU names and saved governors vary by device. A refusal names the actual
command needing permission. The owner may choose to install this small helper
as `/etc/agent-kit/steamos-governor`, owned by root with mode 0755, in a
root-owned `/etc/agent-kit` directory with mode 0755. All parent directories
must be root-owned and not writable by the benchmark user. SteamOS's root is
read-only and image-updated; `/usr/local/sbin` would need unlocking and would
be lost on update. `/etc` is a persistent overlay: this helper and
`/etc/sudoers.d` survive SteamOS updates (verified on a SteamOS 3.8 device). Its
fixed interpreter uses isolated mode; it ignores all environment overrides
and only writes the named CPU's sysfs `scaling_governor` file.

Install on the device as user `deck` (sudo may prompt during installation):

```sh
sudo install -d -o root -g root -m 0755 /etc/agent-kit
sudo install -o root -g root -m 0755 /dev/stdin \
  /etc/agent-kit/steamos-governor <<'PY'
#!/usr/bin/python3 -I
import re
import sys
from pathlib import Path

if len(sys.argv) != 3:
  sys.exit('usage: steamos-governor CPU GOVERNOR')
cpu, governor = sys.argv[1:]
if not re.fullmatch(r'cpu[0-9]+', cpu) or not re.fullmatch(
    r'[A-Za-z0-9_-]+', governor):
  sys.exit('invalid CPU or governor')
root = Path('/sys/devices/system/cpu') / cpu / 'cpufreq'
available = (root / 'scaling_available_governors').read_text().split()
if governor not in available:
  sys.exit('governor unavailable on this CPU')
(root / 'scaling_governor').write_text(governor + '\n')
PY
```

The helper permits any governor the kernel lists for the selected CPU,
including `userspace`; it does not restrict the choice to `performance`.
Bench itself pins to `performance` and restores each CPU's saved value.

Install the OPTIONAL sudoers rule through `visudo`, which validates it before
saving (the editor below takes the rule from stdin). sudo reads
`/etc/sudoers.d` in name order and the last matching rule wins, so the file
must sort after any broader rule for the same user. On SteamOS the `wheel`
file grants `(ALL) ALL` with a password; a rule named before it is silently
overridden, so the name starts with `zz-`. Check with `sudo -n -l`: the
NOPASSWD helper line must appear after `(ALL) ALL`.

```sh
sudo env SUDO_EDITOR=/usr/bin/tee visudo -f /etc/sudoers.d/zz-agent-kit-steamos <<'RULE'
deck ALL=(root) NOPASSWD: /etc/agent-kit/steamos-governor cpu[0-9]* *
RULE
```

The root-owned helper validates exactly two arguments and permits only
`scaling_governor` writes. Change `deck` for another device user; if configuring
a different helper path, use the same absolute path in the sudoers rule.
Do not grant `sudo sh`, unrestricted `tee`, or a user-writable helper.
No rule is needed to run unpinned benchmarks.

## Wake

`wake` sends three rounds of magic packets for the configured MAC about
100 ms apart, then polls ssh for up to 60 seconds. Each round targets
UDP port 9 on the broadcast address and on each distinct IP resolved from
the device's optional `address`. The automatic `NAME.local` fallback is
only for ssh. If one route fails, the other can still work.

A routed VPN may carry unicast traffic while dropping subnet broadcasts.
Unicast can wake the device while the LAN router still has its neighbour
entry. Once that entry expires, the sleeping device may not answer address
resolution requests. Broadcast remains useful on the local network.

`--wait N` changes the wait
(0 to 3600 seconds; 0 sends the packets and checks once). It needs no lease.
It exits 0 when ssh answers and 3 if the device stays unreachable; JSON
contains `awake`. Wake-on-LAN must already be enabled on a wired device.
A Steam Deck on Wi-Fi does not wake this way.

## Notes

- On macOS, a Python interpreter may be blocked from reaching the local
  network by the Local Network privacy setting while system tools are
  not. Title and lease commands use `ssh`. Wake uses Python UDP; a subnet
  broadcast address has worked where unicast failed. Configure the subnet
  broadcast if needed, and check Local Network permission for Python.
