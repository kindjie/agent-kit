"""Publish independent writes after commit and linked records under lock."""

from __future__ import annotations

import fcntl
import re
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from agent_records_core import (
  GIT_TIMEOUT, LOG_LINE_RE, PUSH_TIMEOUT, LockDeadline, LockTimeout,
  RecordsError, active_hook, allowed_path, check_index_lock,
  copy_signing_config, git, git_path,
  journal_path, locks, log_line_time, operation_state, parse_document,
  push_enabled, read_marker, release_for_publication, status,
)


class Upstream(NamedTuple):
  branch: str
  remote: str
  ref: str
  tracking: str
  url: str


def upstream(root):
  """One tracked branch, with a single fetch and push destination."""
  branch = git(root, "symbolic-ref", "-q", "HEAD")[1].strip()
  parts = git(root, "for-each-ref", "--format=%(upstream:remotename) "
              "%(upstream:remoteref) %(upstream)", branch)[1].split()
  if len(parts) != 3:
    raise RecordsError("sync requires an upstream", 2)
  remote, ref, tracking = parts
  merges = git(root, "config", "--get-all", "branch." +
               branch.removeprefix("refs/heads/") + ".merge")[1].splitlines()
  if (not tracking.startswith("refs/remotes/") or
      not ref.startswith("refs/heads/") or merges != [ref] or
      remote.startswith("-")):
    raise RecordsError("ambiguous or unsupported upstream", 2)
  urls = git(root, "remote", "get-url", "--all", remote)[1].splitlines()
  push = git(root, "remote", "get-url", "--push", "--all", remote)[1]
  if len(urls) != 1 or push.splitlines() != urls:
    raise RecordsError("upstream fetch and push destinations differ", 2)
  return Upstream(branch, remote, ref, tracking, urls[0])


def fetch_tip(root, target, timeout=PUSH_TIMEOUT):
  """Fetch exactly the upstream branch and pin the result without FETCH_HEAD."""
  _, out, _ = git(
    root, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune",
    "--no-recurse-submodules", "--porcelain", "--verbose", "--refmap=",
    target.remote, target.ref + ":" + target.tracking, timeout=timeout)
  # The first character is the status (a space for a fast-forward).
  fields = out[1:].split()
  if len(fields) != 3 or fields[2] != target.tracking:
    raise RecordsError("could not verify fetched upstream tip")
  return fields[1]


def oid(root, ref="HEAD"):
  return git(root, "rev-parse", "--verify", ref)[1].strip()


def clean(root):
  operation_state(root)
  check_index_lock(root)
  if journal_path(root).exists():
    raise RecordsError("pending journal needs recovery", 5)
  hook = active_hook(root)
  if hook:
    raise RecordsError("active git hook: " + hook, 2)
  ignored = git(root, "ls-files", "--others", "--ignored",
                "--exclude-standard", "-z")[1].split("\0")
  if status(root) or any(p and p != ".records.lock" for p in ignored):
    raise RecordsError("sync requires a clean tree")


def changed(root, commits):
  """All touched paths, including files later moved, reverted or deleted."""
  names = git(root, "log", "--format=", "--name-only", "--no-renames",
              "-z", commits)[1]
  return set(names.split("\0")) - {""}


def task_id(path):
  match = re.fullmatch(r"(?:archive/)?(T-\d{4,})-[a-z0-9-]+\.md", path)
  return match.group(1) if match else None


def linear(root, commits):
  if git(root, "rev-list", "--merges", "-1", commits)[1]:
    raise RecordsError("cannot reconcile non-linear records history", 5)


def journals(root, commits):
  return git(root, "log", "--format=%(trailers:key=Records-Journal,"
             "valueonly)", commits)[1].split()


@contextmanager
def announce(root, ident):
  """Advertise a live attempt, never infer liveness from a leftover file."""
  path = git_path(root, "records-publishing-" + ident)
  with path.open("xb") as stream:
    try:
      fcntl.flock(stream, fcntl.LOCK_EX)
      yield
    finally:
      try:
        path.unlink(missing_ok=True)
      except OSError as exc:
        raise RecordsError("cannot remove publisher notice: " + str(exc), 5)


def publishing(path):
  try:
    with path.open("rb") as stream:
      try:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
      except BlockingIOError:
        return True
  except FileNotFoundError:
    pass
  return False


def live_writer(root, ident):
  # Trailer text can come from a peer. Only probe generated journal names.
  if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", ident):
    return publishing(git_path(root, "records-publishing-" + ident))
  return False


def queued_ahead(root, tip, count):
  """Every ahead commit must have its own live publisher."""
  rows = git(root, "log", "--format=%H %(trailers:key=Records-Journal,"
             "valueonly,separator=%x2C)", tip + "..HEAD")[1].splitlines()
  ids = {line.partition(" ")[2] for line in rows}
  return len(ids) == count and all(live_writer(root, key) for key in ids)


def pending_dependency(root, other, base=None, head="HEAD"):
  """Inspect the entire outgoing range, including earlier failed commands."""
  if not base:
    code, refs, _ = git(root, "rev-parse", "HEAD", "@{upstream}", check=False)
    if code:
      return False  # sync will diagnose the missing upstream
    head, base = refs.split()
    if head == base:
      return False
  commits = base + ".." + head
  # Some transfers only append a task log. A shared journal still couples
  # that log to the unpublished changelog edit.
  if other:
    code, tip, _ = git(other, "rev-parse", "--verify", "@{upstream}",
                       check=False)
    pending = journals(other, "HEAD" if code else tip.strip() + "..HEAD")
    if pending and set(pending).intersection(journals(root, commits)):
      return True
  # An archive needs proof that no open changelog entry still names it.
  if read_marker(root)["kind"] == "tasks":
    return bool(git(root, "log", "-1", "--format=%H", "--no-renames",
                    "--diff-filter=A", commits, "--", "archive/")[1])
  # Only the header creates links. Notes may contain arbitrary examples
  # of the same fields. A reopened mistake needs a live task again.
  for name in changed(root, commits):
    if not name.startswith(("entries/", "mistakes/")):
      continue
    path = root / name
    if not path.exists():
      continue
    fields = parse_document(path.read_bytes())[0]
    if not fields.get("tasks"):
      continue
    code, data, _ = git(root, "show", base + ":" + name, check=False)
    if code:
      return True
    before = parse_document(data.encode())[0]
    if (before.get("tasks") != fields["tasks"] or
        (fields.get("status") == "open" and before.get("status") != "open")):
      return True
  return False


def overlap(root, kind, base, head, tip):
  # A prior hand cherry-pick can leave one operation on both sides under
  # different commit IDs. Never insert the same journalled log twice.
  trailers = journals(root, head + "..." + tip)
  if len(trailers) != len(set(trailers)):
    raise RecordsError("duplicate records journal in diverged history", 5)
  local = changed(root, base + ".." + head)
  remote = changed(root, base + ".." + tip)
  shared = local & remote
  # Git can merge two allocations with identical .next-id edits silently.
  # Check identities across the live and archived namespaces first.
  if kind == "tasks":
    ids = ({task_id(p) for p in local} & {task_id(p) for p in remote}) - {None}
    for ident in sorted(ids):
      paths = {p for p in local | remote if task_id(p) == ident}
      if len(paths) != 1 or git(root, "cat-file", "-e",
                                base + ":" + next(iter(paths)),
                                check=False)[0]:
        raise RecordsError("duplicate task ID or conflicting move " + ident +
                           ". See docs/records.md to renumber a local "
                           "allocation.", 5)
  for path in local:
    if not allowed_path(path, kind) or path in (
        "README.md", ".agent-records", ".gitignore"):
      raise RecordsError("cannot replay non-record path: " + path, 5)
  for path in shared:
    if not task_id(path):
      raise RecordsError("both sides changed " + path, 5)
  return shared


def merged_log(root, path, base, tip, commit):
  """Only exact appends to a shared log are safe, even for clean Git merges."""
  def text(rev):
    return git(root, "show", rev + ":" + path)[1]

  prefix = text(base)
  before = text(commit + "^")
  local = text(commit)
  remote = text(tip)
  if ("\n## Log\n" not in prefix or not before.startswith(prefix) or
      not local.startswith(before) or not remote.startswith(prefix) or
      "\ufffd" in local + remote):
    raise RecordsError("conflicting task edits: " + path, 5)
  # Sort the complete appended suffix every time. A stable sort puts
  # upstream first on ties and preserves the existing log's prefix.
  lines = (remote[len(prefix):].splitlines(True) +
           local[len(prefix):].splitlines(True))
  if not all(LOG_LINE_RE.fullmatch(line) for line in lines):
    raise RecordsError("conflict outside appended log lines: " + path, 5)
  return (prefix + "".join(sorted(lines, key=log_line_time))).encode()


def replay(root, work, kind, base, head, tip, timeout):
  """Restore disjoint edits verbatim, never silently drop a local commit."""
  shared = overlap(root, kind, base, head, tip)
  copy_signing_config(root, work)
  commits = git(root, "rev-list", "--reverse", base + ".." + head)[1]
  for commit in commits.splitlines():
    paths = changed(root, commit + "^!")
    if not paths:
      raise RecordsError("cannot replay empty commit " + commit, 5)
    if paths - shared:
      git(work, "restore", "--source=" + commit, "--staged", "--worktree",
          "--", *sorted(paths - shared))
    for path in sorted(paths & shared):
      data = merged_log(root, path, base, tip, commit)
      (work / path).write_bytes(data)
      git(work, "add", "--", path)
    # -C carries the author, timestamp, operation and Records-Journal ID.
    # A duplicate or empty patch fails here instead of disappearing.
    git(work, "commit", "-q", "--cleanup=verbatim", "-C", commit,
        timeout=timeout)


def candidate(stack, root, kind, head, tip, timeout):
  """Build a proposed checkout without mutating the records ref or index."""
  if head == tip:
    return root
  linear(root, head + "..." + tip)
  code, output, _ = git(root, "merge-base", head, tip, check=False)
  if code:
    raise RecordsError("no shared records history", 5)
  base = output.strip()
  if base == tip:
    return root
  work = checkout(stack, root, tip)
  if base != head:
    replay(root, work, kind, base, head, tip, timeout)
  return work


def checkout(stack, root, tip):
  """Read a pinned Git revision without changing the live checkout."""
  work = Path(stack.enter_context(tempfile.TemporaryDirectory()))
  # Only immutable Git objects are shared. Refs, index, checkout and
  # configuration live in the private temporary repository.
  (work / ".git").mkdir()
  (work / ".git/objects").symlink_to(git_path(root, "objects"),
                                    target_is_directory=True)
  fmt = git(root, "rev-parse", "--show-object-format")[1].strip()
  git(work, "init", "--template=", "--object-format=" + fmt, "-q")
  git(work, "config", "core.hooksPath", str(work / ".git/hooks"))
  git(work, "checkout", "-q", "--detach", tip)
  return work


def validate(views, only=None, disabled=None):
  from agent_records_changelog import lint_records
  from agent_records_tasks import lint_tasks

  tasks, changes = views.get("tasks"), views.get("changelog")
  errors = []
  for kind, root in views.items():
    read_marker(root, kind, code=5)
  if tasks and only != "changelog":
    errors.extend(lint_tasks(tasks, changes))
  if changes and only != "tasks":
    errors.extend(lint_records(changes, tasks))
  if errors:
    if any("open record names archived task" in msg or
           ": missing task " in msg for msg in errors):
      if disabled:
        errors.append(disabled + " push is disabled. Publish the required "
                      "changes there before syncing this store.")
      else:
        errors.append("For linked changes, run agent-changelog "
                      "--agent ID sync --both.")
    raise RecordsError("records lint failed: " + "; ".join(errors), 5)


class InstallError(RecordsError):
  """A local ref or checkout may have changed before failure."""


@dataclass
class Publication:
  kind: str
  root: Path
  enabled: bool
  target: Upstream | None = None
  committed: str = ""
  head: str = ""
  proposed: str = ""
  tip: str = ""
  delivery: str = "not delivered"

  def delivered(self, ident):
    """A publisher ahead of us may have sent or replayed our commit."""
    ref = self.target.tracking
    code, tip, _ = git(self.root, "rev-parse", "--verify", ref, check=False)
    if code:
      return False
    tip = tip.strip()
    if git(self.root, "merge-base", "--is-ancestor", self.committed, tip,
           check=False)[0]:
      if ident not in journals(self.root, self.committed + ".." + tip):
        return False
    if upstream(self.root) != self.target:
      return False
    self.delivery = "delivered"
    return True

  def guard(self, *, refresh=False, ident=None):
    clean(self.root)
    if upstream(self.root) != self.target:
      raise RecordsError("records HEAD or upstream changed", 5)
    current = oid(self.root)
    if current == self.head:
      return
    advanced = not git(self.root, "merge-base", "--is-ancestor",
                       self.head, current, check=False)[0]
    # A previous publisher can have replayed our commit while we waited.
    # In that case its object ID changes but its journal ID must survive.
    if not refresh or (ident and not advanced and
                       ident not in journals(self.root, current)):
      raise RecordsError("records HEAD changed during publication", 5)
    self.head = self.proposed = current

  def fetch(self, timeout, optimistic=False):
    if upstream(self.root) != self.target:
      raise RecordsError("records upstream changed", 5)
    # A normal write can push immediately when its known upstream is
    # already in local history. A stale rejection forces a fresh fetch.
    if optimistic:
      code, tip, _ = git(self.root, "rev-parse", "--verify",
                         self.target.tracking, check=False)
      if not code and not git(self.root, "merge-base", "--is-ancestor",
                              tip.strip(), self.head, check=False)[0]:
        self.tip = tip.strip()
        return
    self.tip = fetch_tip(self.root, self.target, timeout)

  def prepare(self, stack, views, timeout):
    work = candidate(stack, self.root, self.kind, self.head, self.tip, timeout)
    views[self.kind] = work
    self.proposed = oid(work)

  def send(self, timeout, retry):
    """Return False only for a confirmed stale rejection of this exact ref."""
    if self.proposed == self.tip:
      self.delivery = "delivered"
      return True
    spec = self.proposed + ":" + self.target.ref
    self.delivery = "delivery unknown"
    code, out, err = git(
      self.root, "push", "--porcelain", "--no-follow-tags",
      "--recurse-submodules=no", self.target.remote, spec,
      check=False, timeout=timeout, env={"LC_ALL": "C"})
    if not code:
      self.delivery = "delivered"
      return True
    lines = [line for line in out.splitlines() if line.startswith("!\t")]
    prefix = "!\t" + spec + "\t"
    if len(lines) == 1 and lines[0].startswith(prefix):
      self.delivery = "not delivered"
      reason = lines[0][len(prefix):]
      if retry and reason in ("[rejected] (fetch first)",
                              "[rejected] (non-fast-forward)"):
        return False
      raise RecordsError("git push: " + reason, 3)
    raise RecordsError("git push failed: " + err.strip(), 3)

  def install(self):
    try:
      self.install_revision()
    except RecordsError as exc:
      raise InstallError(str(exc), 5) from exc

  def install_revision(self):
    if self.head == self.proposed:
      return
    # Update only the branch we inspected, conditional on its exact old tip.
    # Never reset over a concurrent writer's edits.
    git(self.root, "update-ref", "-m", "Sync records", self.target.branch,
        self.proposed, self.head)
    if (git(self.root, "symbolic-ref", "HEAD")[1].strip() !=
        self.target.branch or oid(self.root) != self.proposed):
      raise RecordsError("records branch changed during installation", 5)
    git(self.root, "read-tree", "-m", "-u", self.head, self.proposed)
    self.head = self.proposed
    self.guard()

  def report(self):
    delivery = self.delivery if self.enabled else "push disabled"
    text = f"{self.kind}: {delivery}, local commit {self.head}"
    if self.proposed and self.head != self.proposed:
      text += ", proposed " + self.proposed
    return text


def check_journals(roots):
  if any(journal_path(r).exists() for r in roots):
    raise RecordsError("pending journal needs recovery", 5)


def check_companion(stack, views, side, push):
  """Check the real published companion when it differs from the local view."""
  if side.tip == oid(views[side.kind]) and not status(views[side.kind]):
    return
  published = checkout(stack, side.root, side.tip)
  disabled = None if push_enabled(push, side.root) else side.kind
  try:
    validate({**views, side.kind: published}, "changelog", disabled)
  except RecordsError as exc:
    raise RecordsError(str(exc), 3)


def verify_delivery(sent, companion, timeout):
  """A peer may have moved the first ref while the second was being sent."""
  expected = companion.proposed if companion.enabled else companion.tip
  latest = fetch_tip(companion.root, companion.target, timeout)
  if latest != expected:
    with ExitStack() as stack:
      validate({sent.kind: checkout(stack, sent.root, sent.proposed),
                companion.kind: checkout(stack, companion.root, latest)})


def check_pending_transfer(side, companion):
  pending = journals(companion.root, companion.tip + "..HEAD")
  if pending and set(pending).intersection(
      journals(side.root, side.tip + ".." + side.head)):
    raise RecordsError("pending transfer requires agent-changelog "
                       "--agent ID sync --both", 3)


def delivery_order(active):
  """Publish a newly allocated task before its link, an archive after."""
  sending = [s for s in active if s.enabled]
  if len(sending) == 2:
    tasks = sending[1]
    added = git(tasks.root, "diff", "--no-renames", "--diff-filter=A",
                "--name-only", tasks.tip, tasks.proposed)[1].splitlines()
    if any(task_id(p) for p in added) and not any(
        p.startswith("archive/") for p in added):
      sending.reverse()
  return sending


@dataclass
class Publisher:
  """One command's ordered stores, shared lock deadline and Git timeouts."""
  views: dict
  roots: list
  wait: LockDeadline
  agent: str
  git_timeout: float
  push_timeout: float

  def independent(self, side, ident, reconcile):
    """Prepare under shared locks and push outside the records locks."""
    root = side.root
    other = next((r for r in self.roots if r != root), None)
    for attempt in range(2):
      if ident and side.delivered(ident):
        return
      if reconcile and (attempt or not side.tip):
        side.fetch(self.git_timeout)
      while True:
        with locks(self.roots, wait=self.wait), ExitStack() as stack:
          check_journals(self.roots)
          side.guard(refresh=True, ident=ident)
          base = side.tip or side.target.tracking
          if side.enabled and pending_dependency(root, other, base, side.head):
            raise RecordsError("pending linked changes require "
                               "agent-changelog --agent ID sync --both", 3)
          proposed = self.views.copy()
          if reconcile:
            side.prepare(stack, proposed, self.git_timeout)
          else:
            linear(root, base + ".." + side.head)
          validate(proposed, None if reconcile else side.kind)
          side.guard()
          if side.head == side.proposed:
            break
          companion = oid(other) if other else None
        with locks(self.roots, [root], self.wait, self.agent, "install"):
          check_journals(self.roots)
          if oid(root) != side.head or (other and oid(other) != companion):
            # A writer queued behind shared validation won the lock. Reuse
            # the fetched tip but rebuild against both current checkouts.
            if self.wait.remaining():
              continue
            raise LockTimeout("records changed before installation", 3)
          side.guard()
          side.install()
          break
      if not side.enabled or side.send(self.push_timeout, retry=not attempt):
        return
      reconcile = True

  def drain_queued(self, side, linked):
    """Deliver queued writes and prerequisites of a new linked operation."""
    with locks(self.roots, wait=self.wait):
      check_journals(self.roots)
      side.head = side.proposed = oid(side.root)
      if side.head == side.tip:
        return
      count = int(git(side.root, "rev-list", "--count",
                      side.tip + ".." + side.head)[1])
      if not count:
        return
      if not queued_ahead(side.root, side.tip, count):
        if not linked:
          return
        # Only carry an older, unqueued edit when this operation needs it.
        # For instance, publish a task before an entry that names it.
        with ExitStack() as stack:
          try:
            check_companion(stack, self.views, side, True)
          except RecordsError:
            pass
          else:
            return
    try:
      self.independent(side, None, True)
    except InstallError:
      raise
    except RecordsError:
      # The queued writer still owns its result. If its work cannot be
      # sent, check our actual dependency against the published tip.
      side.tip = fetch_tip(side.root, side.target, self.git_timeout)
    else:
      side.tip = side.proposed

  def paired(self, active, push, ident, linked):
    """Both publisher locks span fetch, paired sends and verification."""
    sending = [s for s in active if s.enabled]
    companion = None
    if len(sending) == 1 and len(self.views) == 2:
      other = "tasks" if sending[0].kind == "changelog" else "changelog"
      if len(active) == 2:
        companion = next(s for s in active if not s.enabled)
      elif git(self.views[other], "remote")[1]:
        companion = Publication(other, self.views[other], False)
        companion.target = upstream(companion.root)
    for attempt in range(2):
      for side in active:
        side.fetch(self.git_timeout, optimistic=(
          not attempt and ident is not None and len(active) == 1))
      if companion and companion not in active:
        companion.fetch(self.git_timeout)
        if push_enabled(push, companion.root):
          queued = Publication(companion.kind, companion.root, True,
                               companion.target, tip=companion.tip)
          self.drain_queued(queued, linked)
          companion.tip = queued.tip

      # A stale rejection invalidates the pair. Refresh both upstreams
      # before retrying, including a changelog that already landed.
      sent = self.send_pair(active, companion, push, ident, retry=not attempt)
      if sent is None:
        continue
      if len(sent) == 2:
        verify_delivery(sent[1], sent[0], self.git_timeout)
      elif companion:
        verify_delivery(sent[0], companion, self.git_timeout)
      return

  def send_pair(self, active, companion, push, ident, retry):
    writers = [side.root for side in active]
    while True:
      with locks(self.roots, wait=self.wait), ExitStack() as stack:
        check_journals(self.roots)
        heads = {r: oid(r) for r in self.roots}
        proposed = self.views.copy()
        for side in active:
          side.guard(refresh=True, ident=ident)
          side.prepare(stack, proposed, self.git_timeout)
        sending = delivery_order(active)
        validate(proposed)
        if companion:
          if companion not in active and push_enabled(push, companion.root):
            check_pending_transfer(sending[0], companion)
          check_companion(stack, proposed, companion, push)
      with locks(self.roots, writers, self.wait, self.agent, "install"):
        check_journals(self.roots)
        if any(oid(r) != heads[r] for r in self.roots):
          if self.wait.remaining():
            continue
          raise LockTimeout("records changed before installation", 3)
        for side in active:
          side.guard()
        for side in active:
          side.install()
        for side in sending:
          side.guard()
          if not side.send(self.push_timeout, retry=retry):
            return None
        return sending


def publish(root, other, push, operation, ident, git_timeout=GIT_TIMEOUT,
            push_timeout=PUSH_TIMEOUT, cross=False):
  """Hold records locks for local changes and paired sends."""
  syncing = operation is None
  sides = []
  notices = ExitStack()
  code = None if syncing else 3
  try:
    kind = read_marker(root)["kind"]
    views = {kind: root}
    if other:
      views["tasks" if kind == "changelog" else "changelog"] = other
    sides = [Publication(k, path, push_enabled(push, path))
             for k, path in views.items() if path == root or cross]
    if cross:
      sides.sort(key=lambda side: side.kind != "changelog")
    active = [side for side in sides if side.enabled or syncing]
    for side in sides:
      side.committed = side.head = side.proposed = oid(side.root)
    for side in active:
      if syncing or cross:
        clean(side.root)
      side.target = upstream(side.root)
      if ident:
        notices.enter_context(announce(side.root, ident))
    wait, agent, mode = release_for_publication()
    roots = [views[k] for k in ("tasks", "changelog") if k in views]
    publisher = Publisher(views, roots, wait, agent, git_timeout, push_timeout)
    if mode != "independent":
      publisher.paired(active, push, ident, linked=mode == "linked")
      return
    if cross:
      raise RecordsError("paired publication requires both publisher locks", 5)
    side, = active
    try:
      with locks([root], [root], wait, agent, "publish", publication=True):
        publisher.independent(side, ident, syncing)
    except LockTimeout:
      if ident and side.delivered(ident):
        return
      side.delivery = "delivery unknown"
      raise
  except Exception as exc:
    # Never let a malformed candidate or an unexpected post-commit error
    # reach the CLI as exit 1 ("records unchanged"). Keep the cause.
    if any(s.delivery != "not delivered" for s in sides):
      code = 3
    if isinstance(exc, InstallError):
      code = 5
    if code is None:
      if isinstance(exc, RecordsError):
        raise
      raise RecordsError(str(exc), 5) from exc
    description = (f"{operation} (Records-Journal: {ident})" if operation
                   else "Sync records")
    details = "\n".join(side.report() for side in sides)
    if not details:
      details = "Committed locally, not delivered."
    guidance = ("Inspect the checkout before continuing." if code == 5 else
                "Verify uncertain delivery. Use sync for pending records. "
                "Do not repeat the mutation.")
    raise RecordsError(f"{description}: {exc}\n{details}\n{guidance}",
                       code) from exc
  finally:
    notices.close()
