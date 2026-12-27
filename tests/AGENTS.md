# Focused Tests

## Pull request gates

`PR Gates` runs on pull requests and pushes to `main`. Ubuntu runs the
Python 3.13 unittest suites in parallel jobs for core, records and SteamOS.
Core installs the Markdown preview dependencies and requires the Playwright
fixtures to run with the Ubuntu runner's Chrome. Bundled Firefox and absent
optional tools such as tmux use the existing fixture skips. The macOS 15
job runs the installation doctor, resource and speech suites, including
the native Darwin resource clock test.

The public source job runs ShellCheck on the shipped shell commands,
checks the repository and tess MIT notices, and scans the history reachable
from the tested revision with Gitleaks. `agent-kit PR gate` requires all of
these jobs to succeed. `SteamOS Linux` continues to run separately.

## Review sheet

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_review_sheet tests.test_review_sheet_stage2 \
  tests.test_review_sheet_browser
```

The local opaque-editor prototype adds `tests.test_review_sheet_editor`.
Its CLI cases run on POSIX with task-local trust/configuration. Its five Node
cases exercise the shipped transport and page draft glue without a browser:
commit/rollback failure, synchronous lifecycle refusal, binding immutability,
in-flight storage suppression, quota recovery and refusing a second pending
input. They also check one full factory snapshot with caller/factory mutation
isolation. CLI projection coverage preserves the complete frozen description,
authoritative editor/state/IDs and resolved-file hash while omitting the
redundant raw editor block from the browser payload. These are CPU contract
tests, not browser/media or adoption evidence.
Ordinary `test_review_sheet` and `test_review_sheet_stage2` remain required
regressions. Project adapters also need their independent canonical oracle.

`tests.test_review_sheet_view` covers API2 shipped-page contracts with a
fictional DOM: restored-state mount and explicit roots, single keyboard
dispatch with editable Escape, bound focus/visibility, visual-failure export,
abort-before-dispose, live raw import/export and refresh after owner
transitions, plus cooperative draft checks before owner changes and again
before writes.
Media callbacks also preserve readiness/failure and disposal while skipping
primitive status notifications when no primitive scopes exist; scoped media
transitions and the initial empty header remain covered.
These checks refuse observed competing/unreadable drafts; they do not provide
atomic WebStorage compare-and-swap. They preserve API1
coverage above and do not establish real browser or media fidelity.
The alert-flow contract retains startup and later warnings in normal document
flow immediately after the sticky controls, without truncation or dismissal.
It checks actual parent/order, queued-note delivery, error styling and export
in the existing fictional DOM; browser geometry remains a separate gate.

The Python cases use fictional files and temporary Git repositories to check
build, frozen import/current-input separation, trust refusal and shadowing,
preset merge/deletion, frame mapping, reveal conflicts, bounds, and output
privacy. A synthetic 400x360 comparison fixture checks encoded/page-size
bounds. A Chrome fixture loads 640 generated 400x360 tiles across two cases,
forces eviction from the 32-tile decoded cache, and samples renderer RSS
through load, scrub, playback, case changes, and reload against a blank-page
baseline. It prints encoded bytes, HTML size, cache bytes, and sampled RSS;
its 1 GiB increase limit is a synthetic regression check, not real-case
fidelity or memory acceptance. The browser case
drives `file://` pages using Playwright pinned by `tests/package-lock.json`.
Install with `npm ci --prefix tests` and
`tests/node_modules/.bin/playwright install chromium firefox`. The harness
uses system Google Chrome by default (`channel: 'chrome'`) and falls back to
Playwright's bundled Chromium only when Chrome is absent. It tries bundled
Firefox if installed; Firefox is a known gap on this macOS host, so it reports
SKIP with the absence or launch reason. Chrome is the stage-2 browser gate.
The harness covers a trusted component, sibling readiness, worker and wasm
failure paths, exact paired frames, forced late decodes, reveal revisions,
undo/re-import, and cache size. Each run prints the browser and version and
reports PASS or SKIP separately. The Python wrapper fails if an available
browser fails, and skips only when none can run. Run the browser suite outside
the sandbox so Chrome can launch. Safari is best effort. The harness uses no
remote media or services.
Launch fixtures also check Chrome failure without fallback, missing-Chrome
fallback, the no-browser skip, and browser cleanup when a check fails.
`review_sheet_page_checks.cjs` adds real pointer and Tab editing, text
save/escape shortcuts, sheet-specific download names, safe inline code,
reading measure and dark-mode checks. It measures the pinned bar and card
placement at 1440 by 900 and 1280 by 720, including focus mode. Run it alone
with `node tests/review_sheet_page_checks.cjs .` for focused Chrome feedback.
The single layout fixture covers six viewport heights from 720 to 960,
narrow dark mode, named image sets, keyboard zoom, navigation, progress,
notes, inline help on hover, focus and click, criteria reflow at the CSS
viewport equivalent of 200% zoom, audio decision shortcuts, silent playback
and seeking, draft recovery and both browser
and CLI import. Use system Chrome for the playback check.
The cases also cover select/button/link/native-media focus, a non-colour
selected-answer mark, legacy field visibility, prompt emphasis, media before,
between or after fields, and collapsed details after answer controls. Python
checks reject missing/duplicate presentation references and bind valid
presentation metadata into frozen answer digests without changing v1 results.
Pointer regressions also cover scrolled live messages and their dismissal,
multi-image Compare cycling/closing, shared pixel scale, pointer/`z` zoom,
no Compare for an isolated image or an ordinary group's single-image items,
and explicit cross-item comparison with the source item's title in captions.

The same harness builds an API 2 and an API 1 editor page from one synthetic
bundle, trusted only in its temporary configuration directory, and prints a
separate `editor pages` PASS line per browser. On the API 2 page it checks
that the owner view mounts in the page's dedicated roots (there is no frame),
that the declared stylesheet applies, that the owner configuration carries no
local path, and that load, reload, recovery and both tabs produce no page
error, console error, CSP violation or request beyond `file:`, `blob:` and
`data:`. An edit must reach the stored draft and the downloaded file
unchanged, and that download must pass `import --check-current`. Reload must
restore the draft and reviewer. A refused import must be kept as the recovery
input, block edits and further imports, download unchanged through "Export
recovery input", survive a dismissed confirmation and clear through "Discard
recovery input". A stored draft from another build must be refused at load and
left in storage until that input is discarded. With two tabs, the second
writer must be refused and told, must be able to download the first tab's
draft, and must pick it up on reload. The CSP case requires a violation
event, and no effect, for an injected inline script, a script file and an
injected style. It also requires an `EvalError` from `eval`, a blocked remote
fetch with no request sent, and that a copy of the page with one statement
outside its hash runs no script at all. The
API 1 page has no owner view: it checks export, import, reload and the CLI
import, and records that a state-only page has no cross-tab draft check, so
the last accepted import replaces the stored draft without a warning. The
fixture types into a textarea, which reports LF line ends, so CR in typed
state is not exercised in a browser. One synthetic bundle on one machine is
not usability evidence for a real project editor.

## SteamOS

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos_line
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos_power
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos_game
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos_bench
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos_deploy
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_steamos_build_doctor
```

The `SteamOS Linux` GitHub Actions check runs all seven suites plus
`tests.test_agent_records_privacy` on Ubuntu 24.04. It uses the hosted
image's Python, git and rsync; the first step records the tested revision
and tool versions. These are Linux fixture checks, not live-device or
macOS qualification.

Fake ssh runs remote commands locally with a separate HOME per host.
Game fixtures use invented manifests, Cloud records, saves and processes.
They cover listing, dry runs, lease loss, active games, Cloud and path
refusals, batch removal, shutdown changes, timeouts and manifest recreation.
The fake session cannot establish real Game Mode restart timing or server sync.
Lease inhibition tests fake the systemd user manager and record unit
arguments, expiry and stop/start order across separate ssh invocations.
Tests cover take/renew replacement, release/break/reclaim shutdown, expiry,
opt-out, missing tools/user manager, best-effort startup failure, delayed
unit exits, missing logind locks, failed-unit cleanup
and stop failure preservation. Allow-sleep cases cover stopping without
startup, renewal/reclaim inheritance, holder takeover, retained leases after
stop failure, unknown-state reporting and opt-in JSON fields. Fake ssh keeps
capture files inside its temporary fixture and preserves remote stderr.
Lease fixtures use no detached processes
or PID signalling; these fixtures do not establish real logind locks or device sleep.
Line tests cover order, places, timeouts, signals, silent and returning
clients, a short outage, a lost reply, both kinds, guarded commands and
their renewal, and that waiting guards and timings cannot starve each other.
`fixtures/steamos_lease_before_line.sh` and
`fixtures/steamos_lease_without_guard_tickets.sh` are the frozen device
scripts of older clients; they run against new state and the reverse.
`STEAMOS_TEST_POLL_SECONDS` sets the pause between polls. These tests
stub `systemctl`; `test_steamos` cases without the inhibitor fixture reach
the host's user manager if there is one, so unset `XDG_RUNTIME_DIR` and
`DBUS_SESSION_BUS_ADDRESS` before running parts of it at the same time.
Valve helpers are small fixture scripts; title tests cover lease/pin/name
refusals, exact shortcut arguments, exit-0 JSON errors, invalid leftovers,
exact re-registration mirrors, unsafe remote-path refusal, scoped removal
after non-zero helper exits and Steam sync failures, and device-clock
launch timestamps. Synthetic token fixtures and a recording ssh check that
session bytes never cross the transport on success, verbose logging,
tracebacks or failures. Short-token withholding and IPC-URL redaction must
preserve failure status, including zero-exit sync warnings.
Deterministic copy tests select mDNS before one rsync, reject probe failures
and post-start SSH drops, and start no copy if both addresses are down.
Partial-write statuses 12/23/255 never retry another host or alter its title,
partial or lock fixtures. These cases use fake tools, not live devices.
Logs tests cover recorded launch windows, exact journal arguments, console
timestamp/continuation filtering, line limits, missing records and malformed
epochs. Capture tests fake gamescope/xprop and scp, checking the numeric
Valve protocol, bounded PNG wait, preservation of existing captures and
local outputs, real local SIGHUP/SIGTERM cleanup, PID/time lock recovery
and live-lock refusal, download error precedence when cleanup also fails,
Game Mode refusal, fake-pgrep no-match exit codes and address fallback.
Frametime tests check lease refusals, exact mangohudctl arguments, newest
sessions with unequal member mtimes, base-only refusal before download,
explicit `--partial` downloads and missing-base refusal even with `--partial`,
symlink/unsafe-name exclusion and missing logs.
All new device commands run behind fake ssh; no live capture or MangoHud
control is performed. Download reply and connection-value tests reject
unsafe shell-bound values before transfer or deletion.
Stage/deploy tests verify canonical inventory IDs, the compatible `required`
extension, strict project discovery/config, missing/extra/changed/empty files,
links/traversal and executable permissions. Fake rsync and Valve helpers cover
partial transfer and device corruption, same-version reuse, shortcut JSON
refusals, publication order, rollback without a build and lease/pin refusals.
Build/doctor tests use fake tools and ssh to check literal argv, overlay
precedence, limited expansion, required inputs, redaction, post-build stage,
offline project checks and read-only device diagnostics.
Doctor fixtures cover foreign and caller leases, configured governor helpers
with multi-line sudo rules, configured mains-only power, and idle sleep
inhibition. Power fixtures cover empty supplies with and without the explicit
hardware assertion, battery telemetry missing capacity, offline AC, missing
sysfs, peripheral batteries, malformed entries, and non-boolean configuration.
Remote-interpreter instrumentation checks actual atomic replace without an
unlink of current, and maps synthetic proc symlinks for running-version
retention/list coverage. Retention fixtures protect outside targets and
unrelated entries. These establish transactional filesystem behavior locally,
not live Steam shortcut, runtime, display or hardware acceptance.
Regressions cover a changed start followed by lease expiry before the switch
(old shortcut preserved), explicit post-publication registration refusals, and
a lost prepare reply with a working cleanup connection.
Ledger write/flush/fsync and replacement failures preserve current/history;
expiry during ledger sync is rechecked before publication. Failed log
restoration explicitly requires inspection.
Runtime-file regressions cover safe path/glob configuration, same-version
reuse with cache files/directories, strict stage/upload checks, inventory
hash/missing-file enforcement, unlisted-file refusals and normal rollback
and retention. Include inventory-parent pattern refusal, ignored runtime
path reporting, a request over Linux's per-argument limit, repeated rollback,
phantom ledger retention, and guarded stale lock/partial cleanup. Error
diagnostics, including benchmark JSON errors, strip
the transport connection marker.
Real host HUP/INT/TERM during a fake partial transfer check bounded cleanup,
preservation of current and removal of only the invocation's partial/lock.
Power tests stub sockets, DNS and ssh to check wake packet bytes, broadcast
and unicast destinations, three rounds spaced 100 ms apart, validation,
route failures and unreachable results. Fake user units check command
arguments, inhibition failure, exit status and ssh fallback before launch.
Never use real devices or the network for this suite.

Benchmark tests use `STEAMOS_TEST_SYSFS` only inside the fake device HOME,
in `.steamos-test-sysfs`; the host CLI never forwards this override and the
documented privileged helper never accepts it. Fake sudo enforces `-n` and
the exact governor helper path; fake taskset and perf record their argv.
Tests compare distinct per-CPU governors after success, command failure,
partial pin failure, all three device and host signals, and a transport
drop during COMMAND. They also cover sudo and power refusals, restoration
failure diagnostics, lease/expiry checks, validation before ssh, literal argv
absent from the shell transport, exec failure status mapping, thermal/perf
CSVs and retained device results copied through fake scp. These establish
local lifecycle behavior, not real-device sudoers or performance acceptance.
Overlapping-run coverage verifies refusal without governor interleaving and
automatic lock release after interruption, with no directory for a refused
overlap. Retention cases check default/custom counts, mtime ordering and
preservation of files, other directories and external symlink targets.
Log fixtures write over 64 MiB to each stream and verify size and truncation
notes. Only that high-volume case allows a 60-second child timeout; other CLI
cases keep the 20-second default. Helper tests check default/custom absolute
paths, invalid configuration before ssh, and sudo's exact password refusal.
Heartbeat cases cover timeout with an open idle stdin and closed stdin;
partial restoration failure still attempts later CPUs.

## Read-only installation doctor

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_doctor
```

Fixtures exercise selected/missing commands, symlink resolution and invocation
companions, transitive local imports, executable permissions, syntax errors,
configuration types, existing read locks and contention, recovery journals,
linked-checkout refusal, skill links/references and scoped review prompts.
An audit hook rejects subprocesses, network activity and filesystem writes;
checked tools contain execution sentinels. All inputs are temporary fictional
files. Neither records doctors nor live installs/providers/models run.
Also run `tests.test_agent_records_privacy` for public additions.

## Portable dashboard and README demo

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_agent_dash tests.test_readme_demo
```

Dashboard tests cover default three-pane and optional personal layouts,
summary opt-in, checkout and symlink paths with spaces, stale server PATH,
narrow separate windows, unconfigured records and scoped failure cleanup.
Each pane must start with its view rather than respawn a placeholder: on
macOS a respawn opens a pty while the placeholder's closes, and fails with
ENXIO when the pty slot table is full. Each view waits on its own channel,
signalled after the layout, titles and dashboard option are final; tmux
keeps an early signal for one later waiter only. Real-tmux stubs report
what each view sees at startup. A Timeline that exits at once must not
fail the launch, and one whose wait starts after the signals must start.
Integration cases use an isolated real tmux server, never provider calls.
Demo checks cover labelled app separators and spacing, fixture coherence,
isolation and
production renderer inputs; see [the capture recipe](../docs/demo/README.md)
for real key-driven capture reproduction and its rendering limitations.

## Estimation Skill

For changes to `skills/estimate-agent-work/SKILL.md`, use the synthetic
behavior and routing cases in
[estimate_agent_work_cases.md](estimate_agent_work_cases.md).
Have an independent agent evaluate decisions, including near-misses; these
are behavioral checks, not automated wording assertions. Also run the rules
and privacy suites when changing the skill's always-loaded integration.

Run everything from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -t .
```

`test_md_preview.py` skips unless its dependencies are importable by the
interpreter running the suite; the recipe below supplies them.

## Delegation Command Examples

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_agent_instruction_commands
```

The delegation skill's inline `agent-quota` command examples are checked
against the real argument parser. The check stops before account queries,
cache writes or model calls. Regressions reject the retired `--for` option
and ensure an empty set of examples cannot pass. This checks argument syntax,
not quota availability or the semantics of option combinations.

## Reported Tool Regressions

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_tool_regressions
```

These checks cover repeated task/repository association edits, atomic refusal
of invalid removals, done transfer to a claimed live task, deduplication when
the target is already associated, historical quota readings following current
tables, and an injected commit-object failure with verified rollback and no
automatic retry. Recovery-failure injection checks that both causes survive,
the journal remains, and no retry advice is given.

## Quota Snapshot Identity

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_quota_snapshot_identity
```

These tests use synthetic provider snapshots to cover namespaced quota-ID
hashes without raw-ID persistence, same-email workspace isolation and return,
identity-source upgrades, failed reads, malformed or absent IDs, routing
changes, summary rechecks, and partial daily coverage without zero filling.
Legacy-account display tests cover plan changes, identity migration without
a plan change, inactive logins, preserved snapshots, and distinct quota IDs.
The status suite also checks that superseded snapshots cannot produce tmux
alternate-ready or alternate-reset hints at either display width.

The registered quota suites check that fallback warnings identify the
inventory or custom home without printing account data.
Timeline and summary tests that expect a single home isolate both `HOME`
and `XDG_CONFIG_HOME` from the caller's account registrations.
`tests.test_registered_codex_quota` runs the quota and status commands with
disposable HOME and XDG paths and a fake app-server. It covers live and
cached enrollment, inventory privacy, disabled and unreachable accounts,
in-place collection under shared and exclusive lane locks, and stale
display after empty or failed reads. The lane deadline fixture exercises
slow successive RPCs and a descendant that keeps a pipe open. History
tests cover separate homes with identical quota IDs, login changes and
fresh enrollment with legacy history present. Display cases cover OFF
credit rows, homes named by their shortest unique account abbreviation in
the brief, timeline text and tmux (falling back to home labels for a shared
or missing login), full identities in the account lines and timeline JSON,
tmux widths, and the raw above-99 threshold for registered homes and
Antigravity.
With the `ca18091` Git object available, it compares no-inventory CLI output
and cache bytes, checks the actual home of an explicit custom-home probe,
and runs old and new readers and writers against the same cache with a
fixed clock.

## Registered Claude Code homes

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_registered_claude_quota
```

Run alongside registered Codex, quota, agents, timeline, status and privacy
tests. Temporary homes and a fake CLI exercise identity and policy checks,
locks, cache reconciliation, background refresh, history and display.
The worker fixtures distinguish blocked Claude summaries from stale quota.
Status fixtures cover explicit default directories and native windows. Live
sign-in, credential isolation and terminal layouts need separate checks.

## Registered Antigravity homes

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_registered_agy_quota
```

Run with the other registered home, quota, status and privacy suites.
Synthetic CLIs check hook suppression on registered and standalone probes.
They check the real-home environment, qualified executable,
lock inheritance, source selection, cooldowns, identity, last-known and
duplicate readings, hook filtering, companion and width limits. Include
multi-lane reads, symlinked default transcripts, helper cleanup after
success, final wait timeouts and the reserved identity check budget. Real
sign-in, file storage, plan selection and terminal rendering need separate
owner checks.

## Agent Quota

Run from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_quota
```

The Antigravity collector and rendering fixtures run with
`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_quota_antigravity`.
They cover direct print-mode quota and credit validation, required CLI
windows, byte-bounded stdout, and independent retry deadlines by executable
identity. Deadline fixtures cover expiry, replacement, contention, eviction,
and cache write failure. Rendering coverage includes extreme resets in a
non-UTC zone, untouched windows without a reset, automatic source selection,
overrides, status-line fallback age, and the tmux C/G cutoff. Epoch fixtures
cover raw fractional inputs for both collectors, both window lengths, and
successful exit with only untouched buckets in live and cached reports.
Collector fixtures use synthetic responses. The stdout tests launch Python
children.

`test_agent_quota.py` covers schema-v3 normalization, strict value and
timestamp handling, stale/reset state, scoped buckets, last-good retention,
pace projection anchored at observation time (behind, on-pace, surplus, early,
unknown, reset-soon), binding-limit selection, pace added to older cached
reports, observation-history merging across reset periods, trailing-window
velocity (1h, 5h, 24h consumption summed across resets, coverage spans, and
brief output), recent-burn exhaustion (including nonbinding buckets and
stale/ended observations in brief constraint summaries), the `--models` lineup
document, agent-readable output, private caching, and Codex app-server
failures. Account-switch coverage includes A→B→A quota/credit isolation,
same-account failure retention, legacy-cache migration, unknown identity, plan
changes, bounded account snapshots, changes during collection, and a
single-process RPC fixture with an optional usage timeout. Identity-upgrade
regressions cover older 82%/1% readings labelled as historical identities
after the current tables in brief output and before the heading in verbose
output, a new identity without quota readings, and fresh 100% readings without
inherited history. Timeline
coverage distinguishes same-email plans and keys without changing JSON
emails or merging archived identities' simultaneous resets. Archived accounts
are covered for elapsed and live resets, newest-check ordering, exclusion of
the account last checked, absence when only one account is known, and
narrowing by provider selection. Claude coverage also verifies organization
isolation, cache-owner matching, forced refresh across switches, and rejection
of credential overrides.

Credit coverage includes balances separate from exhausted subscription quota,
unknown/zero/unlimited and invalid values, freshness and failed-refresh
retention, and credit burn/exhaustion estimates with top-ups, duplicate
samples, zero burn, and insufficient or expired history. Token activity tests
cover seven-calendar-day averages, compact formatting,
missing/invalid/duplicate daily data, cached freshness, optional lookup
failure isolation, and app-server method selection. Compact table tests cover
constraints first, recent-burn precedence, credit history warm-up, stale/ended
observations, and visible refresh errors. Detailed output assertions exercise
the verbose renderer. Timeline tests cover quota names without the default
weekly window, day grouping in time order with aligned columns, notes
(`N% left`, burn rates, credits, `stale`), BURN details added in priority
order as width allows, resets read from history (early ones with what was
due, scheduled ones, a fresh window rolling forward not counted, an hour's
visibility, one alert and none on expiry), exhausted quotas and the reset
that restores them, merged simultaneous events, inactive accounts (the
reset that frees a blocked account highlighted, earlier ones `blocked`,
past resets only when likely available), hidden routine 5h items and
noteworthy ones shown, colour that only adds escape codes (urgency,
per-account colours, dim lines, plain output for pipes, `NO_COLOR` and
`TERM=dumb`), the unmerged JSON events, and the CLI paths. Archived-account
tests cover the `Likely available` line and explicit `RESET … ago` in the
text modes, accounts still blocked by a spent account-wide bucket, and
model buckets blocked by a spent account bucket.

Flag-validation tests cover agent-only options without `--agents`
(including abbreviated and `=` forms), options `--models` cannot use, query
timeouts with `--cached`, and meaningful combinations that must still parse
with their defaults.

Colour tests cover `--color` resolution (`always` over `NO_COLOR`,
`never` over a terminal), styled tables that keep their alignment, pace
colours and alerts in `--brief`, keyword highlighting in `--verbose`, the
models brief, and `--color` rejected for JSON output; each checks that
removing the escape codes leaves the plain output unchanged.

The timeline, live and `ready_at` tests live in their own file, which
imports fixtures from `test_agent_quota.py`:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_quota_timeline
```

Live tests drive `run_live` with a fake clock and key-returning wait: the
alternate screen entered and restored, the spinner stepping once a second
between frames, `q` and a lone Escape quitting while key sequences do not,
later frames marking new rows, alerts only with `--notify`, quota queried
only when stale and not `--cached`, alert rules, screen fitting,
notification commands per platform, the `--live` flag rules, and one plain
frame when output is not a terminal.

Run the local agent collector and summary-cache suite:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_quota_agents
```

This covers per-agent token normalization and deduplication, copied/forked
history, model and effort metadata, image omission and newest-first text
limits, local seven-day token averages, source-cache reuse and deletion,
expired claim exclusion from Work and summary inputs, Python 3.9 parsing of
agent-task claim timestamps,
quota/authentication gates, summary cooldown and failure retention, two-call
concurrency across all displayed rows, batches of three with exact ID matching
and per-thread bounds, background quota refresh, unused Claude session
windows, bounded CLI responses, and cache-only CLI behavior. Model calls in
this suite are mocked or use local fake executables; no credits are spent.
Account mismatch defers both providers at selection and before each batch.
Provider-selection tests cover tightest-bucket ranking, cross-provider
provenance, the same-provider opt-out, and initial summaries for idle agents.
Label tests cover the summary/brief pair from one call, briefs that are
missing, overlong, or the wrong type, and the prompt-schema hash that
refreshes stored labels once. Live-helper tests cover stall and dominance
alerts and the per-provider quota header, including its fallback bucket.
The live header reports an account without quota readings and never falls
back to a previous identity's allowance.
Status tests cover Claude Code turns, pending tool calls and `TodoWrite`
progress, Codex turns, script actions, `update_plan` progress, aborts and per-
event token deltas, derived stalled/idle/long states, the uncached 15-minute
rate, busiest-first ordering, and the State/Now/15m columns with colour.
Renderer tests cover width resolution (`COLUMNS`, terminal, unconstrained
pipe), the measured Work width, the brief substituted for a label that will
not fit, ellipsis only when neither fits, and trailing-hour totals in the
footer.

`ReadyAtTest` checks that the recorded `ready_at` agrees with the likely
available rule at several moments (blocked, two blockers, open, a spent
model bucket), stays null for unknown blockers and full snapshots, and is
written by the account cache.

Compaction tests render at every width from 200 down and require the applied
steps to be a prefix of the ladder, no line over the width from 60 columns
up, derived short forms that grow on collision (efforts at least three
characters, the width of their heading), single-width glyphs, unknown
states, models and efforts in full, and the legend only with glyphs. A cache
test keeps summaries across a version change. Action tests keep the end of
commands and paths, and the start of other details; parser tests show the
latest model and effort and the starting directory; Dir labels grow a parent
segment only on collision. A terminal reporting zero columns falls back to
120. Gate tests defer summaries only under 3% left. Summary-input tests
cover activity from Claude and Codex (descriptions, reply first sentences,
reasoning headings), dropped noise messages, objective-only extraction from
automatic Codex goal continuations, scrubbed and bounded activity with the
oldest dropped first, the 15-minute activity refresh, and Now
showing the step just finished. Display tests cover rule-based model names
and middle-clipped Dir, internal sessions sharing one row unless verbose,
folded Now skipping quiet steps and following the label only in spare
room, and a live header that keeps the account
headline, names blocked models, lists each provider's own agents, and fits
the width with one ID style. Claimed-task tests check records IDs against
agent-id's own derivation, owner and helper matching, the Work prefix, and
the claimed_tasks summary input.

Run the status-renderer suite from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_status
```

`test_agent_status.py` covers Claude's native row (session and weekly
windows), wide and narrow tmux quota grouping, warning colours, the per-bucket
pace glyph (behind, surplus, on pace, unknown, burn exhaustion, stale
periods), stale and historical markers, reset formatting, `↻` only when
low or when a surplus over 30% expires within 12 hours, a 5h window
replacing its bucket's weekly one when about to run out (below 10%, not at 10%
or on burn alone, weekly lower, ended period), the soonest inactive-account
weekly reset within 36 hours (excluding the active, full, mismatched, passed,
and session entries), `<name> ready` once an inactive account's `ready_at`
has passed since its check (outranking an upcoming reset), short names for
the active and inactive accounts only when a service has several (`alt`
for an unknown identity), no name for a lone registered Codex home, the
compact fallback past `--max-width`, shortest unique `start…end`
abbreviations for any number of names, skipping limits with malformed
buckets, `?` for a
present service with no limits (and omission of an absent one), no background
refresh while one holds the cache lock, and schema rejection.

## Markdown Preview

Run from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 \
  uv run --with cmarkgfm==2025.10.22 --with nh3==0.3.6 \
  python3 -m unittest tests.test_md_preview
```

Keep the dependency versions in this test recipe synchronized with the
PEP 723 metadata in `bin/md-preview.py`.

`test_md_preview.py` covers path resolution, safe GFM rendering, forced
themes, verified stylesheet caching, repository-relative assets, response
security headers, and live-reload state.

## Attention Notifications

Run from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_speak
```

`test_agent_speak.py` covers option handling with every speech backend
shadowed by a stub, so a regression is recorded in a file rather than read
aloud. It asserts that an unrecognised option exits 2 without speaking, that
a notify payload is never spoken, that `--` still allows a message starting
with a dash, and that mute round-trips. Lock tests cover the private lock
directory, reaping a dead holder, speaking after the timeout
without releasing a live holder's lock, and skipping the lock when its
directory is not a real one owned by the user.

## Always-Loaded Rules

Run from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_kit_rules
```

`test_agent_kit_rules.py` installs `AGENTS.snippet.md` into temporary files:
appending with one blank line, a no-op re-run, replacing a moved snippet in
place, recognising the released unhashed snippet, refusing an edited one
unless forced, refusing duplicate, missing or out-of-order markers without
writing, the records section following both doctors, dry runs, and keeping
symlinks and permissions. Regression tests keep CRLF line endings, refuse
symlink loops, dangling links, non-UTF-8 files and a file changed mid-
update, and ignore marker examples in fenced or inline code. Doctors are
stubbed scripts; nothing touches real instruction files.

## Records Hook

Run `python3 -m unittest tests.test_agent_records_merge` for post-merge
reminders and `agent-changelog new --branch`. Temporary repositories,
synthetic payloads and a local stand-in for gh exercise completion,
single merges, a plain preceding cd, skipped chains and scripts, zsh
equals expansion versus literal flag values, immediate
and deferred auto-merge, renamed repositories and same-name forks,
gh defaults, GH_REPO, explicit repository and working-directory selection,
unresolved targets leaving sweep receipts available, claim and entry
matching, worktree files, per-recipient delivery, fresh-session notices,
receipt pruning, cache expiry and lookup bounds. Sweep timing tests
charge cold imports and record scans to a simulated clock and interrupt
a stalled read using the real wall timer. Check legacy output bytes
and that ordinary commands bypass the merge imports. No live PR or
provider is needed.

For agy adapters run the records discovery suite and
`python3 -m unittest tests.test_agent_attention tests.test_agent_records_privacy`.
The four provider test classes exercise old hooks, mixed session identity,
strict JSON events, pending reminders, inbox timing and pane suppression
using synthetic sessions. No CLI account or model is required.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_hook
```

`test_agent_records_hook.py` covers which shell commands count as lasting
state (worktree, stash, new branch, tool install, service) and which do
not (listing, cleanup, quoted or echoed text), shell wrapper prefixes and
options, nested wrappers, heredoc bodies,
escaped quotes in Codex command input, finding the command in Claude Code
and Codex tool inputs, the PostToolUse context JSON, silence
without records configuration or on bad input, and the session-start
summary through a stubbed `agent-task` and `agent-changelog`.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_inbox
```

`test_agent_records_inbox.py` uses real temporary records repositories.
Its hook cases cover overlapping delivery and ID learning, bounded session
lock contention, and pruning stale state while skipping held locks.
It covers unread addressed lines printed on stderr after writes until
`unread` acknowledges them, broadcasts, lines for other agents never
shown, failed and output-discarding writes never acknowledging, an
unwritable state directory, the 24-hour window without a cursor (older
lines summarised; `AGENT_TASK_UNREAD_HOURS` widens it) and no window
with one, a long backlog printed in batches, a fresh line ahead of a
backlog, `show` and `watch` never acknowledging (also when output is
filtered), `unread` text versus `--peek`/`--json`, `unread` covering
tasks the agent only wrote on or is named on (a lead acknowledging a
worker's message) but not a bare broadcast elsewhere, skipping an
unrelated task without a log, `unread T-NNNN`,
and `unread` refusing without an identity or mid-recovery (exit 5).
With a closed stdout pipe, both buffered and unbuffered `unread` fail
cleanly and leave all messages unread until a successful retry.
Direct cursor-store cases cover monotonic saves (also from concurrent
processes), replacing a cursor after the log shrinks, and an empty
`XDG_STATE_HOME` meaning the default. Hook cases run the sibling
`agent-task`:
delivery at most once a minute and once per session, never
acknowledging, retrying after a closed stdout pipe on the next check,
after a write with discarded output, newest first so a
fresh stop on a later task beats a 30-line backlog in one check, the
window, paging a backlog once and forgetting acknowledged lines,
pruning week-old session state and month-old read cursors, IDs learned
only from the
session's own records commands (not echo, comments, escaped separators
or another command's `AGENT_ID=` prefix; `time`, `env AGENT_ID=` and
line continuations are recognised), the six-second budget, silence
without a session ID, for an unknown ID, without `agent-task`, and while
a pending journal awaits recovery, when the state-creation reminder
still appears. Each silence case also checks a positive delivery.
Forged-line cases refuse control characters and Unicode line separators
in log text and other fields, and check that the log parser splits only
on newlines.

## Agent Records

`test_agent_records_basic.py` checks that `show --json --after` returns
the exact log delta when Known includes an inline `## Log` reference.

The explicit local starter setup tests run with:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_init
```

They cover XDG and sandbox homes, config and environment precedence,
overwrite refusal, a failed second store with manual recovery, both Git
markers, disabled push, machine selection, read-only unconfigured commands,
and explicit read-only doctor reporting.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_agent_attention tests.test_agent_speak tests.test_agent_activity
```

Task-detail regressions cover explicit delegate records IDs in literal tool
calls (including supported Codex wrappers), rejection of prose/dynamic commands
and inherited history, current owner/helper joins and duplicate matches,
unavailable/cache-only lookup, grouped tasks, titles/status/roles, aligned
wrapping and formatted counts. PTYs scroll the new sections before testing
resize and terminal restoration.

Activity tests cover the five human status labels, retained terminal history,
uncertain working/waiting observations with age, expired waits and results,
unknown timestamps, matching plain/live labels, separate uncertain descendant
counts, narrow plain-table compaction, retained expired-wait tool/timeout
evidence, and incomplete discovery on the existing total only (including
grouped internal sessions). Real PTYs cover
navigation, resizing and terminal restoration without provider calls.

Attention tests cover fixed reason codes, safe pane targeting, clearing,
subagent/compact hook suppression, bell deduplication, dead-pane/dashboard
exclusion, and real isolated tmux publication. Speech tests isolate mute and
backend state; real tmux verifies bells despite captured stdout.

Run `python3 -B -m unittest tests.test_agent_records_locks` for writer
progress under overlapping snapshots, bounded admission across both roots,
and read-only compatibility and doctor provisioning on older stores.

Run `python3 -B -m unittest tests.test_agent_records_contention` for reads
and commits during another writer's push, shared pushes, exit codes while
queued, killed publishers, interrupted replay installs, cursors across a
replay and whole records under concurrent writes. It holds a real push open
with a Git wrapper instead of relying on timing.

Run `python3 -B -m unittest tests.test_agent_records_replay` for joint
validation and recovery of both stores, interrupted commands, delivery
evidence and log lines for a task closed on another machine. `HANG` in the
shared fixture only ends a hung child; tests order events with barriers.

Run `python3 -B -m unittest tests.test_agent_records_objects` for lost push
races against a busy remote, the retry limit, author and signature fidelity
of replayed commits, and scoped checks. `CheckTest` requires a check of the
differences to find every fault that a full check finds. Add new lint rules
there if they relate one record to another. `LinkTest` repeats a refused
closure with unusual file names and with Git settings that change the output
of porcelain commands.

Run `python3 -B -m unittest tests.test_agent_records_publish.ScopedWriteTest`
for scoped task and changelog writes, dependency traversal, pending commits
and full audits. The recovery suite checks both live and dead writer
diagnostics in `tests.test_agent_records_recovery_basic`.

Run the records suites from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests \
  -p 'test_agent_records_*.py' -t .
```

The suites launch the three command scripts in subprocesses against temporary
git repositories. A class fixture initializes a tasks/changelog pair once,
then each test copies it to a fresh temporary directory. Tests use a temporary
global git config with signing off and disable system git config. The setup,
lifecycle, records, commands, transitions and watch suites cover identity,
initialization, task claims, permissions, help, checklist corrections
(re-checking, owner-only unchecking, and edits confined to the checklist),
added-check marker text, invalid value markers, legacy ambiguous values,
exact and ambiguous text lookup, non-empty correction reasons,
closing and watch cursors.
`test_agent_records_batch.py` exercises ordered multi-task writes through
the CLI, including one commit and push to a local bare remote, file and
stdin parsing, ownership changes, recipients, unread notices, related
tasks, chained changelog transfers, dirty files, refusal and delivery
failure. Run it with `python3 -B -m unittest tests.test_agent_records_batch`.

`test_agent_records_arguments.py` covers accepted flag variants (`--last`,
`events --json`), changelog `--agent` placement, precedence and `AGENT_ID`
fallback, unchanged abbreviations, and the corrective errors for unknown
flags, misplaced main options and unknown commands.
`test_agent_records_changelog_locations.py` checks accepted paths and brace
lists, rejected prose and separators, writer stderr warnings, and advisory
lint diagnostics for unparseable locations and repository fields.
The planning suite covers dependency declaration/revocation, graph validation,
prerequisite and dependent status views, `next` readiness across closure and
reopening, per-model estimate updates/removal, storypoints, permissions,
invalid inputs without writes, lint rejection and legacy records. Run it alone:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_planning
```

The estimate-policy suite covers default compatibility, warnings, strict
refusal without writes, execution-model selection, partial/unknown estimates,
replacement of unknowns, takeovers, handoffs, resumption, separate helper
selection, registration/removal/closure, actionable warnings, invalid config
and closed tasks. Run it alone:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_estimate_policy
```

The efficiency suite covers atomic create/estimate/claim, invalid startup
without ID allocation, inline claim estimates, expired same-owner renewal
versus takeover, read-only lock access, pending-journal refusal across readers,
and explicitly unverified diagnostic reads:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_efficiency
```

The pending-watch suite leaves a journal as a killed writer would. It checks
that task watch, events and changelog watch keep waiting, resume from their
cursor after the next writer's automatic recovery, and exit 5 without
recovering when the journal outlasts `--pending-wait`:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_watch_pending
```

The recovery and cross suites exercise real git signing children, index
locks, staged deletions, journals, and cross-repository races. The privacy
suite scans tracked and new files;
`AGENT_RECORDS_PRIVACY_DENYLIST` can name a private newline-delimited list
of additional strings. Keep lock and timeout fixtures short so the full
suite stays fast. Lock wait coverage distinguishes a live exclusive writer
from a finished writer whose metadata remains while a shared reader holds
the lock.

For publication changes, exercise both commands against isolated local
remotes. Cover a stale push, concurrent log appends, duplicate allocations,
partial delivery, joint sync of a transfer to a new task and recovery
without repeating the original write. Check that the installer accepts
drift alone and still reports setup failures.
Run `tests.test_agent_records_publish.AllocationTest` and
`tests.test_agent_records_contention.CatchUpTest` for two-clone allocation
races, the number printed after a shared push, offline and batch replay,
preservation of other writers' text and refusal of ambiguous links.
Publication tests distinguish asymmetric links already upstream from
local edits that break the reverse link. They also cover one-sided
header changes, owner heartbeats,
concurrent expiry renewals, equal timestamps and repeated messages.
Check that clock skew and requeue preserve upstream order for a third
clone. Distinguish the sync advice after two rejected pushes from a replay
conflict that blocks other writers. Test requeue with the exact writer and
both reviewed revisions, changed tips, pending journals, multiple commits
and edits to existing lines. Verify the original journal survives.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_agent_records_publish tests.test_agent_records_watch_git \
  tests.test_agent_records_doctor tests.test_agent_kit_rules
```

For a faster records-only run, the optional standard-library runner executes
independent test classes in parallel. Its worker count defaults to
`os.cpu_count()` and it uses the same temporary fixtures:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_agent_records_parallel.py
```

Failure-diagnostic tests use direct core functions and temporary unsigned
repositories; they never invoke records CLIs or production signing. They cover
single- and cross-record original/recovery failure retention, exit code 5,
matching preserved journals, first-side commit retention and no retry advice.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_failure_diagnostics
```

## Coordination and efficiency tools

The structured scheduler pilot has isolated state and real-process tests:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_agent_scheduler tests.test_agent_resource \
  tests.test_agent_efficiency tests.test_scheduler_receipts
```

Scheduler cases must verify admission with independent contenders, release
separate from acceptance, one-use exact grants, stale identities, surviving
children, supervisor loss, recovery holds and launch/release serialization.
Use temporary private state and harmless foreground commands, never live grants.
Receipt metrics fixtures cover independent duration expectations, compatible
snapshot deduplication, conflicting identities/times, missing timing, half-open
release windows and a receipts-only CLI that never scans transcripts.
The producer/consumer CLI check runs a harmless failing command, exports its
actual pending-acceptance release receipt, and measures it without transcripts.
Also run the privacy suite for all public additions and installation smoke
checks when new commands or companion modules need links.

The advisory release evidence checker uses offline synthetic packets:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_release_check
```

Cover exact manual grant identity, failed workloads with successful cleanup,
failed or incomplete independent checks, missing fields, timestamp ordering,
shadow disagreement and invalid JSON. Passing means supplied evidence is
consistent, not independently verified process quiescence or release authority.
No fixture may launch a workload or read live scheduler state.

The read-only live dashboard has its own suite:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_records_live
```

It covers collection discovery and archive transitions, dependencies,
non-predictive estimates, new/done/reopened/removed events, rewritten logs,
selection and filter controls, newest-update default ordering, stable ties,
process-local updated/status/ID sorts, full selected-block scrolling, update times,
semantic row styles, selected-model estimate columns, relative update ages,
two-row headers with secondary health in help/details, grouped scrollable help,
full-screen details and
Ctrl-j/k scrolling with Enter preserved, mouse routing, Unicode width and
terminal sanitization,
stale snapshots, lock contention and unchanged record bytes. Real PTYs test
help, resize, quit and terminal mode restoration after SIGINT, SIGTERM and
SIGHUP. Also run the full records suite after parser/readiness changes.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest \
  tests.test_agent_records_events tests.test_agent_resource \
  tests.test_agent_resource_ownership tests.test_agent_efficiency
```

Events use real temporary records repositories to check the immediate
baseline notice, resuming with added, removed or disjoint tasks, malformed
cursors, coalescing, recipient filtering, cursor advancement, rewriting and
refusal of unverified reads. Event tests also cover opt-in renewal
suppression versus default header delivery,
observed expiry, preserved messages/ownership, actor options after subcommands,
and literal `--` message arguments. Efficiency tests cover the baseline
notice when a shell combines stderr and stdout.
Resource tests run harmless child processes to check default exclusion,
weighted concurrency, full-budget exclusion, all-or-none slot scans, small-job
backfill followed by bounded drain, priority recovery after timeout, signal and
supervisor death, reversed multi-resource order and child credit variables,
legacy gate compatibility, idle-only capacity changes, unsafe file refusal,
timeout, interruption during child execution and exit propagation. Backfill
fixtures control the temporary priority deadline and ticket age under the
turnstile, so subprocess startup cannot expire the intended test phase.
Paused registered contenders prove fitting-head precedence and original-age
successor drain with real child exits; controlled mutations must fail these
oracles. Registration age, no ticket resurrection and malformed live tickets
have focused cases. Timeout, cancellation and death prove ticket cleanup.
Status fixtures verify grouped weights and bound the reported head age using
the stored enqueue time and shared-clock readings around the status call.
They also cover unknown ETA/legacy coverage, bounded busy reads and no
creation or pruning. Notice cases check
exactly-once CPU/GPU waits with explicit VM/alternative-build-machine advice,
no immediate/custom-resource reminder, and no paths.
Fresh configured-idle status must prove exclusive-gate ownership without
creating state. Clock cases use two real processes with different local
origins and an independent shared-uptime oracle; unavailable clocks refuse
cleanly through both main and status. Contended telemetry uses a real held
journal flock and syscall-count/child-start barrier, without a subsecond wall
threshold; batch retention still checks whole rows and the size cap. Real slot
flocks and child markers provide independent admission oracles.
Private history cases check lifecycle/exit timing, payload exclusion, symlink
preservation, complete priority-deadline writes, short-write history recovery,
telemetry-independent wait, monotonic stages/configured budgets, distinct
admission-timeout versus child-exit reasons and the 1 MiB cap. Interactive cases
check effective default/explicit timeouts without long waits, refusal before
state creation or mutation, reason exclusion from output/history, profile
metadata and standard-run compatibility. Real processes verify short timeout
without controller action and cleanup of a TERM-resistant in-group descendant
on timeout or normal leader exit. An independent admitted contender checks
process disappearance at its own start. These checks do not launch native UI
or prove an external UI API cannot relaunch an application.
The ownership suite runs its synthetic cases in a separate interpreter, so
its kernel-denial hooks cannot affect native process tests. The guarded runner
installs denial hooks before importing either its fixture or the CLI. Its
finite fake process accepts only a plain synthetic PID; it does not delegate
to the host kernel. A persistent violation ledger makes a denied operation
fail the run even when production exception handling catches the exception.
The isolated runner keeps its 20-second alarm through interpreter shutdown.
Its parent requires default child-signal handling, a single thread and an
unblocked alarm. It retains the direct child through a 30-second collection
bound and, on failure, a three-second cleanup bound. Cleanup signals only the
unreaped owned PID and always attempts to reap it. Uncertain cleanup stops the
suite; it cannot pass or start another case. Interruption handlers remain
deferred through cleanup, and a secondary failure preserves the first error.
Do not import `agent_resource_ownership_cases.py` directly or bypass its runner.

The 32 synthetic cases check signal-before-reap ordering, lost/reaped and
invalid child identities, one cleanup attempt, deferred interruption during
spawn and handler installation, timeout/cancellation results, continued
admission under repeated or missing cleanup observations, and preservation of
primary failures when diagnostics, history, or shutdown flushing fail. They
use semantic assertions rather than a fixed CLI hash. Group-signal denial
cases distinguish a reaped child with verified group absence from a child
still running, surviving group members, and unknown group state. They cover
the live-observation-to-terminal race, warnings with admission retained,
signal-before-reap ordering, and primary failures with a broken diagnostic
sink. Transient group-observation `EPERM` retains admission without a warning
before the five-second grace expires. Persistent `EPERM` and live-group
observations share that grace without resetting it; other observer errors
still warn immediately. A separate negative control swallows a denied call
and requires a failing runner exit. These
cases complement real foreground-group tests and native Darwin ABI checks;
they do not prove that detached sessions are contained or that orphans are
reaped by the host.

All resource state is temporary; the suite
never changes live capacities or runs CPU/GPU workloads. Efficiency tests use
independent synthetic ledgers for provider accounting, copied history,
cumulative resets, request-record precedence and visibly incomplete input.
Coordination fixtures cover supported call/result envelopes, exact same-thread cell/session resumes,
duplicate and ambiguous reused IDs, unknown/truncated status diagnostics,
bootstrap versus timeout empties,
explicit CLI failures, conservative renewal evidence, malformed inputs and
per-thread compaction counts including unknown durations. Also run the existing
records suites when changing the `agent-task` parser, and the privacy suite
for all public additions. No provider/model calls are made by these tests.

### Agent activity and interactive hierarchy

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_agent_activity
```

Covers conservative foreground wait recognition, cleared and stale waits,
Codex/Claude transcript observations, fork versus spawn ancestry, incomplete
and cyclic hierarchies, descendant summaries, stable selection/collapse,
filter ancestors, working-first default and family-preserving
working/activity/updated/title sorting, status refresh and stable ties
and unknown times, selection and mouse targets after reordering,
family-preserving live limits, title metadata, title-first Unicode-aligned columns, explicit
on-screen ranges and cached task waits without writes. Real PTYs exercise
help, collapse/expand, resize and terminal restoration on quit and signals
while collection is slow. PTY mouse reports exercise clicks and both wheel
directions; timeline clipping covers ANSI colours and wide Unicode.
Run the quota, agents, timeline and task-live suites
when changing their shared presentation or parsing.
Presentation checks cover title-case headings, separate selection/fold
markers, neutral selection and compact footers without spacer rows.
Large-terminal fixtures cover progressive work, activity, model and directory
columns, Unicode alignment, mouse folding and selection after layout changes, and
scroll ranges for a 100-agent list in a tall terminal. Work regressions verify
that a session title cannot hide a generated summary, the raw tool step stays
separate, brief labels fit, and outdated summaries retain their marker.

## Documentation site

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_docs_site tests.test_readme_demo
python3 tools/stage_docs.py
.venv-docs/bin/python -m mkdocs build --strict
python3 tools/check_docs_links.py build/site
python3 tools/check_mermaid.py
```

The diagram check covers the staged homepage and all published references.
Demo regressions also verify production task joins and owner/helper roles
using fictional records identities. Staging checks keep site-only surface
containers out of the portable Markdown source.
Demo regressions check both current and archived accounts through the actual
quota timeline schema. Visually inspect light/dark and narrow layouts; build
success alone does not prove readable diagrams, screenshots or colours.

## Asset library client

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_asset_library
```

Uses fictional backend processes and temporary 0600 configuration files.
Covers literal argument forwarding, full commit identities, unsafe/missing
configuration, help without configuration and backend exit propagation.
The owning backend separately qualifies network trust, verified fetches and
publication; this launcher suite does not prove those operations.

The editor view regression harness also covers owner visibility during group
navigation/search, exact-limit compact downloads, owner-key undo (no undeclared
session undo hook), and explicit editor-state labels. The CLI byte-limit case
runs without Node. The Node harnesses import no page download through the CLI:
the view harness accepts an optional binding argument (`export-limit-review`)
and the editor harness an optional page-path argument (its host cases), but
committed tests pass neither. Only the browser suite sends a real page
download through `import`. Both API1 and API2 preserve opaque
multibyte/escaped text.
Neither Node VM coverage nor CLI success is a real-browser/media fidelity claim.

Local-path regressions build API1 and API2 editor pages with the CLI and
require that no temporary-directory or bundle path appears anywhere in the
page, that the emitted editor carries only the bundle kind, version, API and
digest, and that the frozen resolved file keeps the full bundle record. A
sixth Node case, `cli-binding`, passes that emitted binding through the
shipped transport and checks the configuration handed to the owner factory.
It does not run the generated page itself. Editor script regressions refuse
NUL and closing-script markup in any letter case at trust time.

Editor trust regressions run the CLI against a temporary configuration
directory. Trusting an unchanged bundle twice must leave one byte-identical
trust file; changed files add a row while `editor list` reports the earlier
row as not current; results bound to the earlier bundle import until that row
is untrusted. Malformed `trusted-editors.json` shapes (wrong
top-level type, version or list, rows that are not objects, missing or
non-text fields, invalid JSON and invalid UTF-8) must each be refused by
`editor list`, `editor trust`, `editor untrust`, `build` and `import` with one
message naming the file, exit status 2, no traceback and the file unchanged.
Editor import also refuses a revoked media component or malformed component
trust. With `--check-current`, a changed or missing preset fails import.
The Node page cases require the discard control to read "Discard recovery
input" on editor pages and "Discard stale draft entries" on a page without an
editor.

Component trust/build contracts also cover decoded one-character JavaScript
key literals, escaped aliases, malformed keys and duplicate refusal.

API2 stylesheet contracts verify actual CLI trust/build, exact combined CSS/CSP
hash, mutation invalidation, deterministic order, safe paths, byte limits and
closing-style refusal. Applied styling and CSP violations still need an actual
browser check; Node VM does not enforce browser CSP.

Trusted editor script regressions build API1/API2 bundles with CRLF and lone CR.
They compare the CSP hash with HTML-normalized emitted script text while raw
source inventory and trust hashes remain unchanged. Reviewer regressions cover
saved-draft restoration, import precedence/refusal, and full prepared-envelope
bounds. These CPU checks do not replace actual browser CSP or reload checks.
