# Agent Quota Contract

This is the maintained contract for `agent-quota` schema version 3. The
implementation and fixture tests are the current truth; this document defines
the meanings consumers must preserve.

## What it reads, before anything else

Reporting scans the Claude Code and Codex transcript roots on this machine
to attribute token activity. Nothing is uploaded by that scan.

`--agents` additionally labels threads, and a label is produced by sending a
bounded excerpt of the thread to a model. By default the eligible providers
include the one that did not produce the thread, so a Claude Code transcript
excerpt can be sent to Codex and the reverse. That call spends the chosen
provider's quota or credits.

- `--no-cross-provider-summaries` keeps each excerpt with its own provider.
- `--no-summaries` updates observations and makes no model calls.
- `--cached` skips the transcript scan entirely.

Set `AGENT_QUOTA_SUMMARIZER=1` in an environment to suppress labelling
without passing a flag. Ordinary quota queries never start summarization.

## Output modes

- Default output and `--json` are indented canonical JSON.
- `--compact` emits the same JSON on one line.
- `--brief` emits compact quota and credit tables, constraints first, plus
  token activity by account for Codex. Fresh observations share a checked-time
  footer. Stale or unknown observations, errors and warnings remain visible.
  Ended quota periods show unknown remaining capacity.
- `--verbose` (also accepted with `--brief`) emits detailed text including
  observation timestamps, projections, bindings, and velocity. It cannot
  be combined with `--compact`, `--models` or `--timeline`.
- `--timeline` lists upcoming events grouped by day in local time, in
  aligned columns: when, time, label, quota, account and a note. Labels
  are `RESET`, `EXHAUSTED` (empty now) and `BURN` (a quota or credits
  projected to run out at recent burn, listed only when that comes before
  the reset and only for fresh observations of the checked accounts).
  Quotas are named `Claude`, `Claude 5h`, `Fable`, `Codex` and so on;
  weekly is the default window and goes unnamed. Notes say what each event
  means: `N% left` for the checked accounts, `was N%` (last known,
  unverified) for other accounts, `→ 100%` (`→ ~100%` for other accounts)
  on a reset that restores an exhausted bucket or frees a blocked account,
  `blocked` on a reset while spent account-wide buckets still block the
  account, and `stale` when a checked account's data is not fresh. Events
  with the same moment, type, account and meaning merge
  (`Claude, Fable … was 0% / 56% → ~100%`). 5h items appear only when low
  (under 10%), exhausted, running out, or freeing an account.
  A single-quota `BURN` note adds details in priority order while the line
  fits the terminal (all of them when piped): how long before the reset
  it runs out (`out 5d 8h before reset`), the hourly rate that would last
  until then (`lasts at ≤0.02%/h`), and the busiest agents' shares of the
  last 15 minutes (`15m: co:314e 39%, …`). The shares come from the last
  `--agents` scan; the timeline never scans transcripts itself.
  For an hour after a checked account's quota resets, a past `RESET` row
  shows the change (`60% → 100% left`). A reset is read from the limit's
  history: the reset time moved later than drift allows and either usage
  fell or the reset that was due had passed (a fresh window rolls its
  reset forward until first used, which is neither). One before its due
  time is early and also shows what was due (`early: 1% → 100% left, due
  Tue 06 Oct 01:36 (5d 10h early)`); `--live --notify` alerts it once.
  On a terminal the timeline is styled: `EXHAUSTED` bold red reverse,
  `BURN` bold red within 24 hours and bold yellow later, `RESET` bold
  green, restoring resets highlighted in bold green, quota names bold,
  each account in its own colour, and unverified or stale lines dim italic.
  Piped output, `NO_COLOR` and `TERM=dumb` get plain text.
- `--timeline --compact` emits the same events as one-line JSON, unmerged
  and unfiltered (5h items included), for tools that must not parse text:
  `{"schema_version": 1, "generated_at": ..., "events": [...]}`. Each event
  has `at`, `type` (`reset`, `burn`, `exhausted`), `provider`, `account`,
  `active`, `quota`, `limit_id`, `short_window`, `remaining_percent` (or
  `remaining_credits` with `unit` `credits`), `unit`, `restores`,
  `blocked`, `stale`, `rate_per_hour`, `reset_at` (the reset a `burn`
  event runs out before, else null), and for a reset read from history
  `detected`, `early` and `due_at` (the reset that was due). Events are in
  time order.
- `--live` keeps `--timeline` or `--agents` on screen, refreshing every
  `--interval` seconds (default 30, minimum 5). Both restore the terminal
  on exit. Timeline controls are `q`, Escape and Ctrl-C. Agent controls
  are documented below. Caches are reread each refresh; services are queried
  only when quota data is over five minutes old, never with `--cached`.
  Agent summaries are scheduled at most every five minutes. Provider
  headers report account limits and recent token concentration. Redirected
  output prints one snapshot; agent mode also requires terminal input.
  Requires `--timeline` or `--agents`; incompatible with `--compact`,
  `--brief` and `--models`.
- `--notify` (with `--live`) rings the terminal bell and posts a desktop
  notification (`osascript` on macOS, `notify-send` on Linux) once per
  event: a quota reset passing, an early reset, an inactive account likely
  available, a BURN within an hour, or one agent using over
  70% of its provider's last 15 minutes of tokens (at most hourly).
- `--color {auto,always,never}` colours the text views (`--brief`,
  `--verbose`, `--timeline`, `--agents`, `--models --brief`). `auto`, the
  default, colours an interactive terminal unless `NO_COLOR` is set or
  `TERM=dumb`; `always` and `never` override that, so
  `watch -c -n 60 agent-quota --cached --timeline --color always` works.
  One palette throughout: exhausted bold red reverse, recent burn too high
  bold red, behind red, blocked and stale yellow, surplus blue, likely
  available and recent activity green, on-pace and ended dim, headers bold.
  Styling never changes the visible text or alignment. `--color` with a
  JSON output is an error.
- Both text modes list archived accounts when any exist; see
  [Accounts not checked now](#accounts-not-checked-now).
- `--cached` reads and reevaluates the derived cache without querying a
  service.

An option that cannot affect the chosen mode is an error, not silently
ignored: agent-only options (`--agent-days`, `--agent-limit`,
`--no-summaries`, `--no-cross-provider-summaries`) require `--agents`;
`--models` rejects `--cached`, `--no-cache`, `--strict`, `--cache-file` and
`--timeout`; and `--timeout` and `--claude-timeout` cannot be combined with
`--cached` outside `--agents`, which queries nothing. Abbreviated option
names are recognized.

Renderers consume JSON or the derived cache. They must never parse `--brief`.
An unsupported `schema_version` is an error, not a best-effort input.

The tmux component shows each bucket's weekly window. It shows the bucket's
5h window and reset instead while that period is current, below 10%
remaining, and below the weekly window's remaining percentage; a weekly
window as low or lower is the longer outage and stays in view. Recent burn
alone does not swap them, since it can project exhaustion hours ahead. A
service in the report with no weekly limit to show, such as after a failed
refresh, appears as `?` rather than disappearing. A value is followed by
`↻` and its reset time when 20% or less remains, or when the bucket is ahead
of pace (`▲`) with more than 30% left and resets within 12 hours, since that
surplus is about to expire unused. The time is `HH:MM` today, the weekday
within a week, otherwise the date. Claude Code's status line uses the same
rule.

## Semantics

The root `generated_at` is when the report evaluated its observations. A
service identifies both its vendor (`provider_id`) and product
(`service_id`), records the latest refresh attempt separately from retained
data, and has one of these data states:

- `complete`: the latest collection produced valid recognized data;
- `partial`: some records were rejected, or last-good data survived a failed
  refresh;
- `unavailable`: no usable observation exists.

`refresh.status` is `succeeded`, `not_needed`, or `failed`. `not_needed`
means the provider cache was inside its refresh interval. A failed refresh
records its own attempt and error without changing the timestamps on retained
observations.

Every limit has an opaque `limit_id`, neutral bucket metadata, a window, an
optional availability observation, and a `last_observation`. Scoped buckets
such as Fable and Spark are separate allocations. Their percentages must not
be added to an account bucket or to each other.

Percentages are finite numbers from 0 through 100. `remaining_percent` always
means percentage remaining, and equals `100 - used_percent`. Invalid values
are rejected with a warning; they are never clamped.

An observation keeps its percentage, observation time, reset time, and source
from one source snapshot. Data from separate snapshots must not be combined.
Timestamps are RFC 3339 UTC values.

`freshness` and `period_relation` describe independent facts, evaluated at
`generated_at`:

| Field | Values | Meaning |
|---|---|---|
| `freshness` | `fresh`, `stale`, `unknown` | Whether `fresh_until` has passed |
| `period_relation` | `current`, `ended`, `unknown` | Reset-period state |

A stale current-period observation is usable best-effort data and must be
marked stale. An ended observation is historical evidence only: current
remaining usage is unknown. When the reset is unknown, consumers must not
claim that the observation describes the current period. Cache consumers
recompute both states from the timestamps rather than trusting stored derived
labels indefinitely. A provider can identify a full allowance with no
scheduled reset using `window_not_started`. These allowances can show 100%
remaining without a reset or pace estimate.

Availability is separate from utilization. A blocked event must not fabricate
`100% used` or overwrite a measured percentage.

## Codex account identity and switching

Live collection reads `account/read`, quota, token activity, and `account/read`
again in one app-server process. If the account or plan changes during the
collection, the snapshot is rejected. In single-home mode, the app-server
manages credentials. These are the CLI's credentials. A desktop app using a
different login may report different usage.

The Codex service carries an `account` object with `key`, `label` (email),
`plan`, `observed_at`, and `source`, or null when identity is unknown. The key
is a SHA-256 digest of the case-folded login email, not a credential and not
an anonymization guarantee. Brief and verbose output show the email, plan,
short key, and check time. These identify the account **last checked**;
cache-only readers do not verify the current login. Tmux keeps its compact
quota display without account identifiers. Run a normal quota refresh after
switching; the status refresh will also pick it up.

The current account heading covers only that identity's quota readings.
If it has none, text output says `No quota readings for this account yet.`
Fresh live readings remain visible even before usage history is available;
older identities' values never fill that gap. The `--agents --live` provider
header also reports missing readings instead of using an archived account.

When `account/rateLimits/read` supplies `accountId`, its exact opaque value
is hashed with a separate namespace to identify that quota/credit snapshot.
The raw identifier is never stored. Account reads before and after collection
must agree on email and plan. Optional `workspaceRouting.chatgptAccountId`
values must also be valid and stable when supplied; routing IDs are not
assumed to use the quota ID's namespace. When routing IDs are absent, this
bracketing cannot detect every same-email workspace change. The separate
usage response has no account ID and is not independently workspace-bound.

Without a quota ID, email identity is used only for recognized personal plans.
Other plans retain live measurements and a display label, but have a null key
and partial status. A malformed supplied ID disables history reuse. Provider
ID keys never inherit legacy email-keyed history. While the bounded archive
retains provider-ID evidence for a login, later missing-ID snapshots cannot
restore that login's legacy email history. Fresh readings stay usable with
partial identity and an explicit warning. Background summary rechecks
use the same snapshot identity derivation and compare both key and plan.
A failed identity lookup similarly leaves fresh quota usable as partial data,
without carrying forward history or last-good balances.

In single-home mode, the derived cache has a `codex_accounts` map of at most
eight account snapshots, keeping those most recently checked. Only
`services.codex` represents the account just collected; archived snapshots
are not active allowances and are never summed or used for provider selection.
Switching back restores that account's quota and credit histories, subject to
normal history expiry; text output lists them meanwhile. A plan change starts
new history. Failed quota reads
retain last-good data only for the same verified account and plan. Legacy
unlabelled history is not assigned to the first account encountered.

Local transcript totals remain observations of sessions on this machine.
A thread continued across accounts is not attributed to either subscription.
The tool leaves sign-in, sign-out and switching to the user.

### Registered Codex homes

Place the private inventory at
`${XDG_CONFIG_HOME:-~/.config}/agent-kit/codex-accounts.json`. The quota
reader uses this version-1 subset:

```json
{
  "version": 1,
  "accounts": {
    "desktop-demo": {"role": "legacy-desktop", "run": true},
    "lane-one": {"role": "lane", "run": false}
  }
}
```

Register exactly one `legacy-desktop` for `~/.codex`. Each `lane` uses
`~/.codex-accounts/<label>`. Labels start with a lowercase ASCII letter
and use lowercase letters, digits and single hyphens between segments,
up to 24 characters. The labels `all`, `list`, `login`, `logout`,
`status` and `use` are reserved. `run` is a boolean. The reader ignores
all other fields, including the inventory email. The account identity in
the quota report still comes from the app-server's account read. An
invalid or unreadable inventory uses the single-home report and emits
one warning on stderr. The single-home report and switch history also
apply with no inventory or an explicit `CODEX_HOME` different from `~/.codex`.
`--models` uses its existing model sources.

The desktop stays under `services.codex`. Lane observations are under
`codex_homes.<label>`, with the same service fields. Each registered
service has a `registration` object containing its `label`, `role` and
`run`. Quota, pace, recent burn and credits are calculated independently
for each home. `run: false` marks a home as `[OFF]` in the brief quota and
credit tables and `off` in tmux. It remains eligible for a read when signed in.
Text reports, the timeline and tmux name each registered home by the
shortest abbreviation of its account identity that matches no other home,
ignoring case: its start, `…`, and its end only when the start alone is
shared, so `dev` and `dev2` show as `dev` and `d…2`. A name stays whole when
no abbreviation is shorter. The account lines of the brief and verbose
reports give each home's full identity. A home with no known identity, or
one signed in to the same account as another, uses its label instead. A
single registered home gets no name. Tmux keeps all registered homes inside
one Codex segment.
`--hide-cg-above-99` also hides fresh registered Codex readings above
99% after tmux selects the window to display.
The Codex switch hint and archived-account timeline entries are replaced
by named reset and burn events for the registered homes. Registered
Codex timeline events omit transcript-based consumer shares.

A lane observation uses the ordinary app-server with `CODEX_HOME` set to
the lane's home. The reader holds a nonblocking shared lock on the existing
`.agent-kit.lock` for at most `--timeout` seconds (6 by default, capped at
30). This deadline covers the whole RPC, including process startup and pipe
cleanup. At expiry, the reader kills the probe's process group and releases
the lock. Headless work can share the lock. An exclusive lock held for
sign-in or interactive use skips the probe. The app-server handles its
own state and credentials in that home.

The schema-v3 report cache retains the single-home format. The companion
`report-v3.json.codex-homes-v1.json` stores registered observations and
their per-home histories. With `--cache-file`, the companion uses the
selected report filename plus `.codex-homes-v1.json`. An older reader or
writer can use the original report independently. Each registered home
starts its own history with its first reading. A changed provider identity
starts a new history. A cache-only read before the first registered
observation lists the home as unchecked.
`--cached` applies current
inventory membership and `run` flags without contacting any provider.
A failed read can display the same home's last-known readings with their
original timestamps. It contributes neither usable quota nor a current
burn projection. `--strict` requires a complete reading for each
requested registered home, including disabled homes.

### Registered Claude Code homes

For subscription logins, put a private `claude-accounts.json` beside the
Codex inventory in `$XDG_CONFIG_HOME/agent-kit` (default
`~/.config/agent-kit`). Use the same labels and version, with one
`default` role and zero or more lanes. For example

```json
{
  "version": 1,
  "accounts": {
    "primary": {"role": "default", "run": true, "email": "a@example.test"},
    "second": {"role": "lane", "run": false, "email": "b@example.test"}
  }
}
```

The reader ignores inventory email. It checks the subscription, directory,
email, organization and plan reported by Claude Code. The default uses
`~/.claude` and `~/.claude.json` with `CLAUDE_CONFIG_DIR` unset. A lane
uses `~/.claude-accounts/<label>` for both configuration and state.
Provision real 0700 lane directories and two owned 0600 files in every
home, including the default, before enabling collection. Hold
`.agent-kit.lock` exclusively for sign-in, logout and interactive use.
Headless runs and probes share it. The reader serializes probes with
`.agent-kit.refresh.lock`. Each home's `--claude-timeout` covers contention,
both identity checks and any usage refresh.

The CLI must report `configDirectory`. The policy follows the
[authentication order](https://code.claude.com/docs/en/authentication),
[environment variables](https://code.claude.com/docs/en/env-vars) and
[managed settings](https://code.claude.com/docs/en/managed-settings).
It refuses other credential sources, active or default profiles, provider
and gateway overrides, unreadable settings and detected managed preferences.
The tools supply no command-line settings. File checks cover local settings
and cached policy. They cannot predict a later policy download.
An invalid inventory, custom home, `CLAUDE_STATE_FILE` or `--claude-file`
selects single-home quota with a warning. With no inventory behavior is
unchanged.

`services.claude_code` holds the default and `claude_homes.<label>` the
lanes. Each has a `registration`. The companion suffix is
`.claude-homes-v1.json`. The Codex rules for unique names, disabled homes,
strict results and last-known history apply. An organization or plan change
starts fresh history. Live homes replace archived hints. Transcript totals
cover the shared projects tree once. Consumer shares are omitted. Paid
Claude summaries require the verified, enabled default. The Claude status
line checks the session transcript path against the selected home, shows
`?` on conflict and prefers native session windows over cached values.

## Claude Code account identity and switching

Claude collection checks `claude auth status --json` before and after reading
usage. The documented command reports authentication status; its observed
JSON fields supply the email, organization ID, and subscription type. Each
check waits at most 15 seconds: it normally answers in under one, but a
shorter cap failed under memory pressure. See the
[Claude CLI reference](https://code.claude.com/docs/en/cli-reference).
The service's `account` uses the same display fields as Codex, with
`source: claude.auth/status`. Its key hashes the case-folded email together
with the organization ID so different organizations do not share history.
Neither credentials nor raw organization/account UUIDs enter the report.

Usage still comes from the undocumented `cachedUsageUtilization` state.
Its `accountUuid` must match the local `oauthAccount.accountUuid`, whose email
and organization must match the CLI identity. A changed account, changed
plan, legacy unlabelled report, or changed source-cache content forces a
`/usage` refresh even inside the normal refresh interval. The
`usage_cache_digest` binds reusable cache contents to the verified report;
it is not a credential. If refresh fails, only the same verified account
and plan can retain previous observations. A changed or unverified login
cannot inherit another account's quota. An unknown cache owner is rejected.

`claude_accounts` holds at most eight last-known snapshots, independently of
`codex_accounts`, and is displayed on the same terms. Switching back restores
that account's retained history;
plan changes restart burn history. Cached reports show the identity last
checked, not a fresh authentication result. Local transcript totals remain
machine-wide observations and are not assigned to an account.

Only the normal first-party subscription login is supported for identity
attribution. API-key, bearer-token, OAuth-token, named-profile, and separate
credential-store environment overrides leave identity unverified instead of
assuming that saved profile metadata describes the effective credential.
The cache format is not a provider guarantee; concurrent clients sharing
that file can still race with collection. This tool never switches accounts.

## Accounts not checked now

For Codex, these archive views apply in single-home mode. Registered
Codex timeline rows carry the account identity in the JSON `account` field,
or the home label when that identity is unknown or shared with another
home; text rows use the home's short name.

Alternate-account lists, timeline events and tmux alternate hints omit a
legacy Codex email-keyed snapshot once a later quota-ID snapshot exists for
the same login, including
after a plan upgrade. Saved snapshots remain intact; quota and credit history
are not merged. Distinct quota IDs remain separate even with the same email.

`--brief` and `--verbose` list eligible archived snapshots whose account is not
the one its service just checked, newest check first, under `Other accounts
(historical; unverified)`. In `--brief`, these snapshots and reset-based
availability estimates follow the current quota and credit tables. In
`--verbose`, they precede the current account headings. Each account explicitly
says `not current account` and shows its label, short key, plan, and check
time; each of its buckets shows the last known remaining
percentage and its recorded reset: `(in <duration>)` while it is ahead,
`reset time UNKNOWN` when none was recorded, and, once the reset is behind
the report's `generated_at`, `RESET <time> (<duration> ago)` followed by
either `likely 100% now (was N%)` or `was N%, blocked`.

When several identities of one provider share an email, timeline text adds
the short key (or `workspace unknown`), plan, and `current account` or
`not current account` to distinguish their rows. Their events are kept
separate when merging simultaneous resets. Timeline JSON retains the email
in `account` and the existing `active` flag.

An account is `LIKELY AVAILABLE` when at least one bucket has reset since
its check and no account-wide bucket is still at 0%. Both text modes then
lead with a `Likely available (reset since last check; not verified):` line
naming it, since that usually means full quota on the other account. This is
the strongest claim available without signing in: the account is not
queried, and switching back is what confirms a reset.

Model-scoped buckets, such as Fable, are sub-limits of the account: their
use also counts against the account-wide buckets. While an account-wide
bucket is at 0%, a model bucket that still has capacity reads `Blocked` in
`--brief` and `blocked` in archived snapshots and `--timeline`.
`--timeline` also lists an unqueried account's resets since its check
(`<duration> ago`), but only when the account is likely available, and
highlights them. For an account still blocked by spent account-wide
buckets it instead highlights the reset of the last of them, when the
account becomes usable, and marks earlier resets `blocked`.

Each archived snapshot carries `ready_at`, the moment its account becomes
likely available under the same rule: the reset of the last spent
account-wide bucket when one is at 0%, otherwise the first reset of a
bucket below 100%; `null` when a blocker's reset is unknown or nothing is
below 100%. It depends only on the snapshot, so it is fixed when the cache
is written.

For Claude and single-home Codex, tmux appends `<name> ready` (`<name>✓`
when narrow, green) when an archived account's `ready_at` has passed since
it was last checked, which usually means full quota on that account.
Otherwise it shows the soonest weekly reset among those archived accounts
when it falls within 36 hours, as `<name>↻<time>`. It skips snapshots
already at 100% remaining, since that reset restores nothing. `<name>` is
that account's shortest unique abbreviation among the service's accounts, as
for registered homes, and the active account's value carries its own. With
one known account no names are shown; an account whose identity is unknown
appears as `alt`.

An account only appears here if it was checked at least once while signed in.
Legacy unlabelled history is never attributed to an account, so quota
observed before per-account tracking existed is not shown.

## Pace

Every limit carries a derived `pace` object, recomputed whenever the report
is evaluated, including `--cached` reads of a cache written before pace
existed:

- `reset_in_seconds`: seconds from `generated_at` to the reset; null unless
  the period is current.
- `window_share_remaining_percent`: share of the window still ahead at
  `generated_at`.
- `projected_unused_percent`: allocation left at the reset if the observed
  average burn continues; negative means exhaustion before the reset.
- `state`: `behind` (projection below 0), `surplus` (at or above 25),
  `on_pace`, `early`, or `unknown`.
- `reset_soon`: reset within 3600 seconds.

The projection is anchored at the observation time, when the percentage was
true, so re-evaluating a stale observation later never changes it; only
`reset_in_seconds` and the window share move. `early` means less than 5% of
the window had elapsed at the observation, which is too little to project.
`unknown` covers ended or unknown periods and windows of unknown length.
Projections are never clamped.

Each service carries `binding_limit_id`: the limit with the lowest
projection, ties broken by lower remaining percent, or null when no limit
projects. Neither provider reports which models draw on which scoped
bucket, so the report does not filter by model: readers apply the account
bucket plus any bucket named for the model in use. A guessed match would
hide a binding bucket whenever a new model broke the naming pattern.

Verbose output labels binding as period-average and separately names each
current-period bucket whose recent burn projects exhaustion before reset,
including its freshness. A surplus binding is not permission to accelerate
when another applicable bucket is constrained. The delegation skill owns
throughput decisions; the report supplies observations and projections.

## History, burn, and velocity

Each limit keeps a `history` list of raw observations (`observed_at`,
`reset_at`, `used_percent`) carried forward from the derived cache. A new
observation is appended when its time differs from the last entry and either
its percentage changed or at least 300 seconds passed. Entries from earlier
reset periods are kept so velocity can span resets; entries older than 90000
seconds are pruned, and 1000 entries is the backstop cap. `--no-cache` has no
previous report, so it carries no history and derives no burn or velocity.

History is the one place separate snapshots sit side by side. They are never
merged into a percentage; the derived `burn` object is a rate across them:

- `rate_percent_per_hour` and `span_seconds`: from the oldest and newest
  entries inside the trailing 10800-second window, requiring at least two
  entries at least 900 seconds apart, else null.
- `exhausts_at`: when the remaining percent runs out at that rate; null when
  the rate is not positive.
- `exhausts_before_reset`: true when `exhausts_at` precedes the reset. This
  is the current signal; `pace.state` stays the period-average view.

The derived `velocity` object reports consumption over trailing windows
ending at `generated_at`, keyed `1h`, `5h`, and `24h`. Each window carries:

- `used_percent`: percentage points of this bucket consumed in the window.
  Within one reset period only increases count; when consecutive entries
  belong to different periods (reset times more than 60 seconds apart), the
  newer entry's usage counts as consumption in the new period. A bucket that
  is exhausted and refilled keeps counting, so a value can exceed 100.
- `rate_percent_per_hour`: `used_percent` divided by the covered span.
- `span_seconds`: the covered span, from the baseline entry to the newest
  entry. The baseline is the last entry at or before the window start when
  it lies within 600 seconds of it, else the earliest entry inside the
  window. A span shorter than the window means the history does not cover
  all of it.

All three are null when fewer than two entries, or a span under 900 seconds,
fall in the window. Velocity is evidence of demand, not a projection; it is
derived for ended and unknown periods as well as current ones, and verbose
output prints it with the covered span whenever it is shorter than the
window.

## Codex credits

Codex services optionally carry a `credits` list, one observation per
reported bucket, separate from `limits`. Each entry contains `bucket`,
`has_credits`, `unlimited`, and `balance`, plus `observed_at`, `fresh_until`,
`freshness`, and `source`. Balance is a nonnegative decimal string preserving
provider precision, in credits, not currency or percent. Missing or invalid
fields are null (unknown); missing credit details do not mean zero credits.
Brief output rounds balances to two decimal places. Credit balances from
different buckets must not be added; they may describe the same funds.

Credits do not change subscription percentages, binding limits, quota pace,
or exit status. Failed
collection retains last-good credits with their original timestamps;
successful responses that omit credits clear the old credit observation.
Cached reads recompute freshness, and older schema-v3 caches without credit
details remain readable.

Each credit entry has its own `history` of timestamped decimal balances and
derived `pace`: `rate_credits_per_hour`, `span_seconds`, `exhausts_at`, and
`seconds_until_empty`. Pace uses observations in the trailing three hours,
requiring at least 15 minutes of coverage. A balance increase starts a new
estimate, so a top-up cannot appear as negative spending. History uses the
same retention, sample spacing, and entry cap as quota history. Unknown or
unlimited balances clear history and have unknown pace. `--no-cache` cannot
derive a rate from its single observation.

Exhaustion is projected from the latest history point using the unrounded
rate; cached reads move the countdown without moving the exhaustion date.
Zero observed burn has no exhaustion estimate. An elapsed estimate has a zero
countdown, not a claim that the observed balance is now zero. Brief output
shows credits/hour and time until empty; insufficient history is explicit.
These are estimates from net balance changes: purchases or adjustments
between samples can hide consumption. Credits have no reported reset or
expiry here, so they receive no `behind`/`surplus` judgment.

The source is the `credits` field of the documented
[Codex app-server rate-limit response](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt).

## Token activity

Successful daily usage responses with incomplete consecutive seven-day
coverage keep averages unknown; the text view names the incomplete period.
Missing days are not assumed to have zero tokens.

Codex's optional `token_usage` observation comes from the documented
`account/usage/read` endpoint. Brief output adds one line with average
tokens/hour, tokens/day, and tokens/week over seven consecutive provider
calendar dates ending at the latest reported date. These are activity
averages, not measured hourly usage, rolling 24h/168h totals, or a forecast.
The latest date may be incomplete or delayed; the end date is always shown.
Provider dates are used as given without assuming a local timezone.

`period_start`, `period_end`, and `average_tokens` retain the exact period
and unrounded averages in JSON. Brief output abbreviates thousands, millions,
and billions as K/M/B. Missing dates are not assumed to be zero: fewer than
seven consecutive valid daily totals leave averages unknown. Duplicate dates,
invalid counts, and malformed dates are rejected. `status` is `complete`,
`partial`, or `unavailable`. Collection time and freshness are separate from
the dates represented by the data; cached reads recompute freshness.

Token activity is account-wide. It does not affect quota, credits, or exit
status. The optional lookup has a timeout of at most five seconds; failure
records an error under `token_usage` without failing quota collection or
carrying forward an old token summary.

## Model lineup

`--models` reports the live model and effort lineup as a separate document
(`"document": "models"`) and never refreshes quota. Claude Code effort levels
come from the `--effort` line of `claude --help`; model aliases are not
enumerated there, so consult the Agent tool's model list. Codex models come
from its undocumented models cache (`~/.codex/models_cache.json`, override
with `--codex-models-file`); hidden entries are skipped and unrecognized
shapes produce warnings instead of guesses. The exit status is 0 when either
tool's lineup was readable.

## Local agent view and work summaries

`agent-quota --agents` displays recent local Codex and Claude Code sessions
in a separate table. `--agent-days N` selects the activity window (default
one day, maximum 30). In live mode, `--agent-limit N` selects up to N parent
groups (default 100, maximum 100) and retains their observed descendants.
Non-live output limits individual agents (default 20, maximum 100). The
collector still scans at most 100 transcripts per refresh and flags incomplete
coverage. Children are grouped beneath displayed parents. The view reports
observed token totals, cached-input share, model, effort, last transcript
activity, and a short Work label. Width comes from `COLUMNS`, then the
terminal when output is a terminal. Redirected or piped output is
unconstrained, so labels are shown whole rather than fitted to a terminal
that is not there; this is the usual case for another program reading the
table. Otherwise Work takes whatever width the other columns leave, up to
120 characters, shows the brief label when that is too narrow, and
truncates only when neither fits. Activity is not proof that a process is
running. Model and effort are the latest the transcript records. Model names
are shortened by rule, never by table, so a new model still reads correctly:
`claude-`, `gpt-` and `codex-` prefixes and date suffixes go, and a trailing
version joins its name (`opus5.5`, `6-sol`, `auto-review`); `--compact` and
`--verbose` list every one seen. Missing metadata is unknown, never inferred
from current configuration.

Each row also shows where the agent is, derived from its transcript without
model calls:

- **State**: `Working` covers an open turn, reasoning or a tool call.
  `Waiting` means a recognized foreground wait was observed. `Idle` means
  a parent or subagent turn ended; `Stopped` means it was aborted. These
  endings retain their age instead of becoming unknown after 20 minutes.
  `Unknown` means no usable status observation. An old working/waiting
  observation, or a wait past its deadline without a recorded result, keeps
  its last status with `?` and age, such as `Waiting? · 25m ago`.
  These are transcript observations, never process-liveness claims.
  Details retain the event, timestamp, tool/wait information and uncertainty
  reason. JSON retains its legacy `state` field; `observed_activity` keeps
  detailed states and adds `uncertain` and observation `age` in seconds.
- **Claimed tasks**: when agent-kit's `agent-task` is configured, Work leads
  with the tasks an agent holds (`T-0007 · …`, or `T-0007+2` for three) and
  `--compact` lists them as `tasks`. An agent is matched by the records ID
  `agent-id` derives from its session variable: the provider and the first
  16 hex digits of the SHA-256 of its session or thread ID. A Claude
  subagent shares its parent's session, so its tasks appear on the parent.
  Explicit `--agent ID` values in supported literal records-tool calls also
  identify helpers that use a separately assigned records ID. These observed
  IDs are matched against current owner/helper fields; task mentions, work
  labels and inherited fork history do not establish an association.
  Shell compounds, dynamic shell/JavaScript and unsupported wrappers are not
  interpreted. Repeated actor flags use the last explicit value.
  The list is read once per view with `agent-task list --json`. Details
  mark lookup unavailable when agent-task is absent, unconfigured or slow;
  `--cached` marks it skipped, since it starts no processes.
- **Dir**: the directory the session started in (`cwd` in `--compact`),
  shown by its last segment, `~` for home, with parent segments added only
  where two directories would otherwise look alike (`git/app`, `work/app`).
  Long names are clipped in the middle, never at the end, since sibling
  worktrees share a start. Later `cd`s are ignored: they wander into scratch
  and subdirectories, while the start names the project or worktree.
- **Now**: for a working agent, plan progress such as `2/5 Run tests` when
  the agent keeps a Claude Code `TodoWrite` list or a Codex `update_plan`
  plan, otherwise its pending tool call (`Bash: make test`, or the tools a
  Codex script calls). Between tool calls it is the step just finished
  (`after Bash: …`), or `activity unknown` without a recorded action.
  Commands, paths and URLs are clipped from the left of the detail (`Bash: …&& git push`),
  since their end says most; multi-line commands show their first line.
- **15m**: uncached tokens in the last 15 minutes. Rows are ordered busiest
  first, then by state and recency; children stay beneath their parents.

A process can die without a transcript event. The view does not infer a stall
or emit a stall alert from silence alone.

`--agents --live` displays a collapsible tree with explicit branch connectors.
It defaults to working-first sorting: agents and groups with a current
`Working` observation come first, retaining collector activity order within
each tier. Uncertain `Working?` observations remain in the other tier.
Press `s` to cycle working-first, collector activity, newest update and title.
Families stay together; newest-update sorting includes descendants' updates.
Sorting is local to the view and preserves selection and collapse choices.
Mouse wheel moves selection, or scrolls details under the pointer. Click a
row to select it; click its fold marker to collapse/expand.
Space toggles a group; Left collapses or selects its parent; Right expands
or selects its first child. `j`/`k` or arrows select, `gg`/`G` jump, Ctrl-d/u
move half a page, `/` filters while retaining ancestors, Enter toggles details,
`[`/`]` scroll details, `?` opens help, and `q`/`ZZ`/Ctrl-C quit. Selection
and collapse choices follow agent IDs across refreshes. Groups start
collapsed to show the overview; Space reveals their children. The footer
reports the on-screen row range, rows exposed by expansion/filtering, and
total loaded groups and agents. Collapsed rows summarize all observed descendants, distinguishing
working, waiting, idle, stopped and unknown agents. Uncertain working or
waiting counts retain `?` and are separate from recent activity.
Rows lead with recorded session titles, falling back to the work label.
Tree connectors stay with the title; IDs, states and descendant summaries
occupy a separate column when the terminal is wide enough. Codex titles come from its local session index; Claude titles come
from title events, with custom titles taking precedence. Enter reveals the
full title; filtering includes titles. No model call generates these titles.
Wait targets and results ready for a parent are explained in details; the
main row stays `Waiting`. Unknown targets remain unknown. Fork ancestry alone
is not a parent/subagent relationship. The existing total shows `N+ agents`
when discovery is incomplete: at least N agents were found. Details explain
scan/display limits, unreadable evidence, missing parents or cycles. This
inventory-wide marker does not label every family's counts as incomplete;
no extra header or footer rows are added.

Wait detection accepts typed agent waits, foreground Claude delegate calls,
and simple foreground `agent-task watch` or cursor-based `events` commands.
It ignores background calls, prose, shell compounds and unrecognized wrappers.
Details start with associated task IDs, titles, statuses and owner/helper
roles, then group Activity, Session and Evidence under separate headings.
Fields align and wrap; token counts use thousands separators. Failed or
cache-only task lookups are labelled, rather than presented as no tasks.
Task-match evidence names the records ID used. Scroll with `[`/`]` or the
mouse wheel over details. The existing pane size and header/footer rows stay
the same. Details show wait conditions, targets and observation age. No watcher registry
or watcher count is maintained. Task live details read only the existing agent
cache, optionally selected with `--agent-cache-file`; they never scan sessions
or start a collector. Missing or stale data is unavailable, not zero watchers.
Refresh collection runs off the input loop so slow collection cannot block
navigation or exit. Internal grouped rows represent their busiest member's
observation, not proof that every member shares that state.

Internal sessions, such as Codex's automatic reviewers (`guardian`), are
many, short-lived and never summarized, so the table shows one row per
provider and label: its busiest member's state, the group's total tokens,
and a count in Work (`5 guardian sessions`). `--verbose` and `--compact`
list each session. When Now is folded into Work, the label comes first and
the step follows only in room the label leaves (at least 12 columns); only a
step in progress with a real detail qualifies, so `after …` steps and bare
tool names such as `exec: write_stdin` are dropped. The State legend keeps each
glyph with its meaning when wrapped.

When a terminal width applies, the table compacts one step at a time, in
this order. The first two steps apply whenever any Work label would not fit
whole: fold Now into Work; show legacy State as a glyph and compact age (`▸`
working, `⬥` waiting, `∙` idle, `!` stalled, `✓` done, `✗` aborted, `+` for
a long turn) with a generated legend. Observed states retain explicit labels. The rest apply only while Work would
stay under 30 columns, stopping as soon as it fits: drop Cache; drop Seen
(State's age covers it); shorten agent IDs to the shortest unique provider
prefix and ID suffix (`cl:9cf6`, growing on collision); clip the middle of
Dir to 16 columns, keeping its first segment and its end
(`gameproj…defects`); drop lifetime Tokens; shorten efforts to their
shortest unique prefix among the rows shown (`Eff`); shorten model names
with an ellipsis; drop Dir. Short forms are derived from the values shown,
never from a fixed table, so new models, efforts, states or providers appear
in full rather than mis-abbreviated. Glyphs are Unicode width N or Na
without emoji forms. Piped output is unconstrained and never compacted. The
footer wraps to the width.

The agent cache keeps work summaries across cache-version changes; only the
parsed sessions are rebuilt.

`--agents --verbose` adds full IDs, parent IDs, labels, model/effort/speed
sets, token breakdowns, parser warnings, and summary state. `--agents
--compact` emits the separate `document: agents`, schema-version-1 JSON
document carrying both labels, plus `status` (the parsed state, turn start,
last event, pending action, plan progress and recent turn durations) and
the derived `state`, `turn_age`, `long_turn`, `now` and `recent_tokens`; it
omits source paths, token events and message excerpts used as summary
input.
`--cached` neither scans
transcripts nor starts model calls. `--no-cache` scans without reading or
writing caches and does not generate summaries. `--no-summaries` updates
observations without starting model calls. Ordinary quota queries never
start summarization.

The collector reads undocumented local JSONL formats. Claude messages are
deduplicated by message ID, retaining the maximum observed counters across
repeated fragments. Claude input includes uncached input, cache reads, and
cache writes; Codex input already includes cached input. Reasoning counts
are subsets of output, not extra tokens. Codex cumulative counters are
differenced, excluding pre-fork observations and handling counter resets.
Claude rows belonging to another session are excluded from a copied root
transcript. Totals are per-agent observations, not family rollups or billing
records. Oversized (>4 MiB), malformed, and incomplete records are skipped
and reported; such sessions may have incomplete counts.

The private `agents-v1.json` cache sits beside the quota cache and is
separately locked and atomically written with mode 0600. It stores parsed
observations, bounded user text, and summaries. Unchanged source files are
not reread. Deleted sources and sources untouched for 30 days are pruned,
along with their summaries. One scan processes at most the 100 most recently
modified candidate transcripts and reports truncation. Root overrides are
`--codex-sessions-dir` and `--claude-projects-dir`; `--agent-cache-file`
overrides this cache without moving the quota cache.

Work falls back to a recent message excerpt or agent label immediately.
Changed text schedules a detached refresh, never blocking table display.
Requests batch up to three threads assigned to the same provider, with a
36,000-byte batch prompt limit and unchanged per-thread input limits. IDs
are validated before any result is cached; missing, duplicate, or unknown
IDs fail the batch and preserve old labels until the normal retry.
At most two CLI calls run concurrently across workers (one cache lock),
and each pass covers all displayed sessions due for a summary. Each agent
has a five-minute attempt cooldown, including failures. A new owner message
refreshes a label at once. Changed agent activity or task-list step
refreshes it only when the label is at least 15 minutes old, so a busy
agent is relabelled at most about four times an hour. Unchanged inputs reuse
summaries indefinitely. Every displayed session with owner messages or
activity is eligible, regardless of inactivity. Old
summaries survive failures and quota deferrals; verbose output marks a
summary outdated when its input hash differs. Attempts are saved before
calling a model, so a worker crash does not cause an immediate retry storm.

Summary input combines four signals, because the owner's latest message
may be a question or aside rather than the work in progress:

- **Owner messages:** at most the latest six real user messages, each
  limited to 1,000 characters, with a 4,000-character total budget
  allocated newest-first. Interruption markers and bare acknowledgements
  (`yes`, `ok`, `Restarted`) are dropped.
- **Agent activity:** the agent's last 12 steps, oldest first: each tool
  call as the agent described it (a Bash `description`, a message
  `summary`) or else its action, the first sentence of each reply, and
  Codex reasoning headings. Each is capped at 300 characters, which covers
  99.5% of observed replies; task-list writes are left to the next signal.
- **Task list:** the current `TodoWrite` or `update_plan` step and count.
- **Claimed tasks:** up to five `agent-task` tasks the agent owns or helps
  with (in progress, in review or blocked), the strongest sign of its
  assignment.

The prompt asks for the work in progress rather than a side question or a
finished step. In all three, images become `[image attached]`, runs of 120
or more base64-like characters become `[data]`, and image bytes and
attachment paths or URLs are omitted. Tool steps can name ordinary files and
commands. Over the byte cap, the oldest activity is dropped first, then the
oldest messages. Recognized skill injections, environment/instruction
blocks, tool results, and subagent reports are excluded.
Automatic Codex goal-continuation messages contribute only the enclosed
user objective; their wrapper, instructions, and accounting are excluded.
The previous summary is included for continuity. The serialized UTF-8 prompt
is capped at 12,000 bytes. One call returns two labels: a summary budgeted at 60
characters and a brief at 28. Models overrun character budgets, so the
summary is retained whole up to 120 characters and the brief doubles as the
repair when the summary will not fit the table. A missing, invalid, or
overrun brief is dropped rather than shown truncated; the row degrades
without failing, and the fuller summary is truncated instead. The prompt
schema is part of the cached input hash, so a schema change refreshes stored
labels once. This is bounded text extraction, not a general secret detector.

By default, either provider may summarize either tool's transcript. Among
providers passing all quota gates, choose the one with the most remaining
percentage in its tightest applicable bucket; ties prefer the transcript's
original provider. Unavailable subscription authentication falls back to
the next eligible provider. Use `--no-cross-provider-summaries` to restrict
new calls to the original provider. This does not erase existing cached
summaries. Summary provenance is recorded in JSON and verbose output; `~`
marks fallback excerpts in the table.

Codex calls use Luna at low effort; Claude calls use Sonnet at low effort.
CLI calls use ephemeral
sessions and isolated temporary working directories; Claude tools are
disabled, and Codex uses read-only sandboxing with shell, multi-agent, skill
discovery, and web search disabled. Calls have a 45-second timeout; a timed
out process group is killed. Summary sessions are not persisted, preventing
recursive summarization. Claude also receives a $0.05 per-call budget.

Before summary calls for either provider, the worker checks the account against
its quota snapshot, refreshing quota if the login differs. It checks again
before each batch and defers on mismatch or unknown identity. This reduces
the switching race but cannot prevent a login change after the check.

Automatic calls require verified subscription authentication and fresh,
complete quota with at least 3% remaining in every applicable account/model
bucket; a spent account bucket therefore blocks its model limits too. Pace
and recent burn do not gate labels, which are cheap: they are deferred only
when no provider qualifies. Missing, stale, or failed quota defers the
summary. Purchased credit balance never overrides this gate. The background
worker refreshes missing or stale quota before choosing a provider. A fresh, explicitly unused
Claude five-hour window (zero use, no reset, inactive) does not block calls;
the weekly and applicable model limits still apply. These checks are
advisory, not a provider-enforced guarantee against credit spending during
concurrent work. Authentication or model-call failures retain the fallback.

## Claude local token activity

The Codex token line is explicitly labeled Codex. Claude Code has a separate
line showing hourly/daily/weekly averages from the trailing seven days of
**observed local transcript usage**. It is not an account-wide measurement
and is not directly comparable to Codex's provider-calendar-day totals.
Remote/deleted/unscanned sessions are absent. The collector considers seven
days of Claude files even when the agent table uses a shorter window.
Message IDs are deduplicated across copied
sessions; cached tokens are included once in total input. The same line
reports the trailing wall-clock hour and how many agents produced it, which
is where current spend is visible; per-agent rates are not shown because
nearly every row is idle within that hour.

Ordinary quota queries refresh these local observations without any model
calls; cached queries recalculate the window and freshness from the agent
cache. JSON exposes this under Claude's `token_usage` with
`scope: observed_local_sessions` and a `recent_hour` object holding that
window's deduplicated token total and distinct agent count; it does not
affect quota exit status.
The inventory cap and parser omissions can make this a partial measurement.

## Sources and cache

### Registered Antigravity homes

A private `${XDG_CONFIG_HOME:-~/.config}/agent-kit/agy-accounts.json`
enables per-home readings in aggregate, background and provider-only
reports. Start with disabled lanes while enrolling. For example,

```json
{
  "version": 1,
  "accounts": {
    "primary": {"role": "default", "run": true},
    "demo": {"role": "lane", "run": false, "credits": false}
  }
}
```

Use Codex label rules and reserve `trust` as well. An optional private
`email` field is ignored. Invalid inventories warn once and fall back to
single-home behavior. Register exactly one default at `~/.gemini` and
provision each lane under `~/.agy-accounts/<label>` with owned 0700
directories. Each home needs owned 0600 `.agent-kit.lock` and
`.agent-kit.refresh.lock` files. Quota takes the first shared and the
second exclusive. Hold both exclusively for sign-in and interactive use.
An independent per-home deadline file keeps failed probe cooldowns across
report paths and `--no-cache`. The 30-second read budget includes lock
waits, qualification, identity checks and optional credits.

Registered CLI reads pin the executable and keep the password database
home as `HOME`. The default uses normal storage. Lanes use
`--gemini_dir` before the command and force file storage. Only macOS
lanes are enabled. An empty-directory probe must report signed out and
log forced file storage before use. A private marker in the lane parent
binds this check to file identity and SHA-256. Unsupported binaries fail
closed. Exclude API keys, ADC, gateway, project, storage and server
overrides and provider settings from the environment and configuration.
Only Google OAuth logins are supported.

The same login must be reported before and after `usage --json` and
optional print-mode `/credits`. The zero-turn and zero-token checks
below apply to both. Credits default on for the default and off for
lanes. Set the boolean `credits` explicitly to change this. A credit
failure alone does not discard quota. A repeated login contributes
capacity once. Login or plan changes start fresh histories. Login status
does not report a plan, so some entitlement changes are undetectable.

Source selection below still applies to the default. A hook snapshot is
a session observation and carries its original time. Registered hooks
require an absolute transcript path under the real default home. Forced
file storage suppresses recording. Lanes always use CLI reads except
when the source is off. Disabled homes never run and prevent strict
success. A busy, disabled or failed home may show its last reading,
excluded from current capacity and burn.

The default remains in `services.antigravity`. The report adds
`antigravity_homes.<label>` for each lane and `registration` for every
home. The companion appends `.antigravity-homes-v1.json` to the report
path. Account lines and timeline JSON include observed identities. Tmux
uses one Agy group with short names, registration labels for ambiguous
names, and no name for a single home. Under width pressure, the most
constrained group represents each home. A trailing `+N` counts omitted
entries when even that cannot fit.

### Google Antigravity

Run `agent-quota antigravity --brief` with a signed-in `agy` CLI.
A normal headless query saves the source choice for later aggregate and
tmux refreshes where `agy` is available. Set
`AGENT_QUOTA_ANTIGRAVITY_SOURCE=cli` to select headless collection explicitly.
`AGY_BIN` can name the executable when the status process has a different
PATH. Set `AGENT_QUOTA_ANTIGRAVITY_SOURCE=off` to disable collection and
hide cached Antigravity readings.

The single-home headless collector calls the installed CLI's
[`/usage`](https://antigravity.google/docs/cli/commands/usage) directly.
It requires a successful local command result with zero model turns,
zero tokens, and valid quota buckets with explicit window labels. It then
tries [`/credits`](https://antigravity.google/docs/cli/commands/credits) and
requires its own successful local result and a valid credit balance.
The result shapes come from observed CLI output.

[Print mode](https://antigravity.google/docs/cli/headless/) can send an
unrecognized slash command to a model. The collector writes a one-hour
retry deadline before launching either command and clears it after
validation succeeds. Each command has its own deadline by executable
file identity, so an updated binary can be tried immediately. The
collector dispatches only after it can save the deadline. It holds the
executable stable with a temporary hard link and reads at most 128 KiB of
stdout plus one byte to detect overflow. Its subprocesses disable
[self-updates](https://antigravity.google/docs/cli/troubleshooting/#resolve-self-updater-locks-and-failures).

Gemini and Claude/GPT each have separate weekly and five-hour windows.
In tmux, `Agy` shows one whole percentage per group. When both appear,
`G` labels Gemini and `C/G` labels Claude/GPT. A lone Gemini reading
appears directly after `Agy`. The
five-hour window takes over when it is the immediate constraint or the
only available window for that group. The CLI report shows both windows.
Pass `--hide-cg-above-99` to `agent-status tmux` to hide C/G when its
selected window last reported more than 99% remaining.
Pass `--max-width COLUMNS` to switch to the compact form whenever the wide
form would be longer than that; the default never switches.
An exact Unix-epoch reset and a raw remaining fraction of exactly 1 identify
an allowance that has yet to start, as does a fraction of exactly 1 with no
reset at all, which is how `agy usage --json` reports it. The collector
checks both before formatting timestamps or percentages. The report shows
100% remaining with no reset or pace estimate. A fractional reset in the
epoch second or an exact epoch reset with any other remaining fraction is
invalid. AI credits are shown separately from quota. Single-home headless
results supply no account identity, so both quota and credits show as
unverified and carry no historical burn projections. A failed refresh cannot
reuse an earlier unverified reading. `--cached` still displays the saved
observation with its original timestamps and starts no quota-provider
process.

For an account-bound observation, configure the documented
[Antigravity status line](https://antigravity.google/docs/cli/statusline/)
in the CLI's settings:

```json
{
  "statusLine": {
    "type": "command",
    "command": "agent-quota antigravity --record-antigravity-statusline",
    "stack_with_default": true
  }
}
```

The first usable capture enables Antigravity for aggregate and tmux
refreshes using the same cache directory. By default, a capture less than
five minutes old takes precedence. At five minutes, refreshes prefer a
successful headless reading and fall back to the capture with its original
timestamp if the headless query is unavailable. Set
`AGENT_QUOTA_ANTIGRAVITY_SOURCE=statusline` to use only the capture at any age,
or `cli` to use only the headless collector. The hook keeps a mode 0600
snapshot of the quota, session identity and observation time. It ignores
unrelated fields and preserves the timestamps of recently seen snapshots
when sessions alternate. The report and tmux reevaluate freshness on every
read. The snapshot identifies the session that supplied it, with no
assertion about the current login. It
carries no credits or history from the headless source. Tmux and desktop
notifications omit the email. Remove the hook to stop writing new captures.

### Claude Code and Codex

Claude Code data comes from its advisory `cachedUsageUtilization` state,
refreshed with the CLI's `/usage` command without session persistence. That
cache is undocumented, so schema changes fail visibly and last-good derived
data is retained. `fetchedAtMs` is milliseconds since the Unix epoch.

Codex data comes from the documented app-server
`account/rateLimits/read` method. Source identifiers are stable strings and
never expose local filesystem paths.

`agent-quota` exclusively owns provider refresh, normalization, refresh
locking, and atomic writes to its private derived cache. A failed refresh does
not replace or retimestamp last-good observations. Status renderers only read
the cache and start non-blocking background refreshes, and none while a
refresh already holds the cache lock. They skip limits whose bucket or window
is not an object instead of failing the whole line.

## Exit status

Normal execution succeeds when at least one requested service has a usable
current-period observation or Antigravity reports an untouched allowance.
`--strict` additionally requires every requested service to be `complete`.
Historical-only or unavailable reports fail even though their observations
remain in the output for diagnosis.
