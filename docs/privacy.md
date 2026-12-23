# Privacy and observation limits

[Back to the introduction](../README.md).

<p align="center">
  <img src="assets/moss-and-muggs/decor/leaf-divider.png" width="180" alt="">
</p>

## What it reads, and what leaves the machine

`agent-quota` scans the Claude Code and Codex transcript directories on this
machine to attribute token activity. That scan uploads nothing.

```mermaid
flowchart LR
  subgraph Local[Your machine]
    T[Local transcripts] --> A[Activity scan and view]
    Q[Quota CLI and local cache]
  end
  Q -->|Refresh requests| P[Provider quota services]
  P -->|Quota readings| Q
  A -.->|Summaries enabled: bounded excerpts| M[Model provider]
  M -.->|Generated summaries| A
```

Quota refreshes contact provider services. The model provider can differ from
the thread's original provider; the dashboard disables summaries by default.

With a Codex homes inventory, the quota reader uses only the account labels,
roles and launch flags. Reports name each home by an abbreviation of its CLI
account identity, or by its label when that identity is unknown or shared.
Account lines and JSON reports give the CLI's account identity. A live lane
check runs the app-server in the registered home under a shared lock. The
app-server handles its credentials. Quota caches store observations and
account identity fields.
[Registered Codex homes](../bin/agent-quota.md#registered-codex-homes)

[Registered Claude Code homes](../bin/agent-quota.md#registered-claude-code-homes)
use CLI authentication status and per-home state. The reader checks settings
and profile presence locally and leaves subscription credentials to the CLI.
The private companion stores labels, launch flags, reported email, a digest
of email and organization, plan, quota observations and history. Status
lines can reveal account abbreviations. Shared transcripts and memory are
visible across homes. Summaries can send excerpts from any of those sessions
using the verified default Claude login or an eligible alternate provider.

Antigravity quota is optional. Headless collection asks the signed-in
`agy` CLI for quota and, after a valid quota result, credits. Print mode
can send an unrecognized slash command to a model. The collector accepts
only local results with zero model turns and zero tokens. Before either
command runs, a private cache stores a retry deadline keyed by the command
and the executable file identity.
The optional status-line hook stores a private snapshot of the signed-in
session's email, plan if present, quota windows and observation time.
It discards unrelated fields such as transcript paths and conversation titles.
The derived report can include that email. Registered Antigravity homes also
store observed Google OAuth addresses, quota history and registration
labels in the private companion cache. The reader ignores inventory email
fields. Brief and verbose account lines and timeline JSON can show full
addresses. Tmux uses abbreviations or registration labels. Choose labels
that are safe to display. Desktop notifications omit these identities.
Lane authentication uses file storage in private directories. Qualification
records an executable fingerprint and discards the temporary probe logs.
Quota never reads credential contents.

When summaries are enabled, `agent-quota --agents` can label threads by
sending a bounded excerpt of the thread to a model. By default the
eligible providers include the one that did not produce the thread, so a
Claude Code excerpt can be sent to Codex and the reverse, spending that
provider's quota or credits.

- `--no-cross-provider-summaries` keeps each excerpt with its own provider.
- `--no-summaries` updates observations and makes no model calls.
- `--cached` skips the transcript scan entirely.
- `AGENT_QUOTA_SUMMARIZER=1` in the environment suppresses labelling without
  a flag.

`md-preview` serves the document's own directory on loopback. Passing
`--repository-assets` widens that to the enclosing repository, which makes
every sibling readable by any local client for as long as the server runs.
Version-control directories are never served.

## SteamOS devices

`steamos` keeps device configuration in
`$XDG_CONFIG_HOME/agent-kit/steamos.json`, a pinned Devkit source cache in
`$XDG_CACHE_HOME/agent-kit/steamos-devkit/`, and optional per-user project
build overlays in `$XDG_CONFIG_HOME/agent-kit/steamos-projects/`. Local
captures, frametime CSVs and benchmark copies go to the paths you choose.
Keep private input paths in the overlay rather than a public project config.

On each device, it uses a lease directory and `~/.agent-kit-steamos-lease.log`
in the user's home. The lease holder identity (`agent-id` or `user@hostname` by
default) is stored in the lease info, lease log and launch ledger, readable by
anyone with device access. Set `STEAMOS_LEASE_HOLDER` or the config `holder` to
override it. An exported `AGENT_ID` also names the holder, ahead of the config
`holder`, so a configured privacy name does not apply while it is set; use
`STEAMOS_LEASE_HOLDER` or `--holder` to keep the name. While someone waits in
line, `~/.agent-kit-steamos-line/` holds their holder identity and purpose, or
the program name of a waiting guarded command; while a guarded command runs,
`~/.agent-kit-steamos-guards/` holds its holder identity and program name,
without arguments. Each is removed at the end. After a lost connection it stops
counting in 3 minutes, but the file stays until the next entry is added there.
The device also stores title launch times in `~/.agent-kit-steamos-launches`,
benchmark runs in `~/.agent-kit-steamos-bench/`, the capture lock at
`~/.agent-kit-steamos-capture`, temporary capture files under
`/tmp/steamos-capture-*` (removed after download), and MangoHud
`~/mangoapp_*.csv` files when frametime logging is enabled. The user unit
`agent-kit-steamos-lease-inhibit` inhibits sleep while a lease is held. Devkit
titles live under `~/devkit-game/`, Devkit helpers and their
`~/devkit-utils/.agent-kit-pin` marker under `~/devkit-utils/`, and versioned
deploys inside each managed title. Each title has `deploys.log` and a
`.steamos-deploy-lock`; lease recovery can leave
`~/.agent-kit-steamos-lease.removed.*` or
`~/.agent-kit-steamos-lease.mutex.stale.*` entries. Bench runs are retained
until later runs prune them according to the configured count; see the [command
reference](../bin/steamos.md#benchmarks).

Device commands cross the network by ssh to your configured devices; wake
uses a local-network UDP broadcast, which may go to a configured directed
broadcast address. The first Devkit helper install for a
pin fetches Valve's GitLab repository at that commit, unless you configure
a different source. The command sends no data to any other service. Your
agent or build command may have its own network behaviour.
