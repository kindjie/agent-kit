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
  GIT_TIMEOUT, LOG_LINE_RE, PUSH_TIMEOUT, LockTimeout, RecordsError, active_hook,
  allowed_path, check_index_lock, copy_signing_config, git, git_path,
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
    path = git_path(root, "records-publishing-" + ident)
    if publishing(path):
      return path
  return None


def queued_ahead(root, tip, count):
  """Every ahead commit must have its own live publisher."""
  rows = git(root, "log", "--format=%H %(trailers:key=Records-Journal,"
             "valueonly,separator=%x2C)", tip + "..HEAD")[1].splitlines()
  ids = {line.partition(" ")[2] for line in rows}
  return len(ids) == count and all(live_writer(root, key) for key in ids)


def pending_dependency(root, other, base=None, head="HEAD"):
  """Inspect the entire outgoing range, including earlier failed commands."""
  if not base:
    code, tip, _ = git(root, "rev-parse", "--verify", "@{upstream}",
                       check=False)
    if code:
      return False  # sync will diagnose the missing upstream
    base = tip.strip()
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
  if base != head:
    replay(root, work, kind, base, head, tip, timeout)
  return work


def validate(views, only=None):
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
      errors.append("For linked changes, run sync --both.")
    raise RecordsError("records lint failed: " + "; ".join(errors), 5)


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


def paired_companion(active, views, push, timeout):
  """Return the peer revision that must remain stable across a send."""
  sending = [side for side in active if side.enabled]
  if not sending or len(views) == 1:
    return None
  if len(sending) == 2:
    # The changelog goes first. Its proposed commit must still be current
    # once the task send finishes.
    first = sending[0]
    return first.root, first.target, first.proposed

  # With only one push, a pending companion edit cannot justify delivery.
  # Joint sync may have already prepared an incoming fast-forward.
  if len(active) == 2:
    other = next(side for side in active if not side.enabled)
    path, target, tip = other.root, other.target, other.tip
    expected = other.proposed
  else:
    path = views["changelog" if sending[0].kind == "tasks" else "tasks"]
    if not push_enabled(push, path) and not git(path, "remote")[1]:
      return None  # A local-only store needs no remote.
    clean(path)
    target = upstream(path)
    tip = fetch_tip(path, target, timeout)
    expected = oid(path)
  if tip != expected:
    raise RecordsError("companion differs from upstream. Run "
                       "agent-changelog --agent ID sync --both", 3)
  return path, target, tip


def publish(root, other, push, operation, ident, git_timeout=GIT_TIMEOUT,
            push_timeout=PUSH_TIMEOUT, cross=False):
  """Retry only independent writes. Paired publication keeps both locks."""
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
    released = release_for_publication()
    if released is None:
      # All local writers are excluded until both sends finish. A peer
      # clone is independent, so never retry one half of a rejected pair.
      with ExitStack() as stack:
        for side in active:
          side.tip = fetch_tip(side.root, side.target, git_timeout)
          side.prepare(stack, views, git_timeout)
        companion = paired_companion(active, views, push, git_timeout)
        validate(views)
        for side in active:
          side.guard()
        code = 5
        for side in active:
          side.install()
        code = 3
        for side in active:
          if side.enabled:
            side.guard()
            side.send(push_timeout, retry=False)
        if companion:
          path, target, expected = companion
          if fetch_tip(path, target, git_timeout) != expected:
            raise RecordsError("companion changed during publication. "
                               "Verify both remotes and run sync --both", 3)
      return

    if cross:
      raise RecordsError("paired publication requires both records locks", 5)
    wait, agent = released
    roots = [views[k] for k in ("tasks", "changelog") if k in views]
    side, = active

    def prepare(reconcile):
      nonlocal code
      if reconcile:
        if upstream(root) != side.target:
          raise RecordsError("records upstream changed", 5)
        side.tip = fetch_tip(root, side.target, git_timeout)
      with locks(roots, wait=wait), ExitStack() as stack:
        if any(journal_path(r).exists() for r in roots):
          raise RecordsError("pending journal needs recovery", 5)
        side.guard(refresh=True, ident=ident)
        # A paired command could have committed and failed while we
        # waited for publication. Check the actual range we would send.
        base = side.tip or side.target.tracking
        if side.enabled and pending_dependency(root, other, base, side.head):
          raise RecordsError("pending linked changes require agent-changelog "
                             "--agent ID sync --both", 3)
        proposed = views.copy()
        if reconcile:
          side.prepare(stack, proposed, git_timeout)
        else:
          linear(root, side.target.tracking + ".." + side.head)
        validate(proposed, None if reconcile else kind)
        side.guard()
        if side.head == side.proposed:
          code = 3
          return
        companion = oid(other) if other else None
      with locks(roots, [root], wait, agent, "install"):
        if (any(journal_path(r).exists() for r in roots) or
            (other and oid(other) != companion)):
          raise RecordsError("records changed before installation", 5)
        side.guard()
        code = 5
        side.install()
        code = 3

    try:
      with locks([root], [root], wait, agent, "publish", publication=True):
        if ident and side.delivered(ident):
          return
        prepare(syncing)
        if side.enabled and not side.send(push_timeout, retry=True):
          prepare(True)
          side.send(push_timeout, retry=False)
    except LockTimeout:
      if ident and side.delivered(ident):
        return
      side.delivery = "delivery unknown"
      raise
  except Exception as exc:
    # Never let a malformed candidate or an unexpected post-commit error
    # reach the CLI as exit 1 ("records unchanged"). Keep the cause.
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
