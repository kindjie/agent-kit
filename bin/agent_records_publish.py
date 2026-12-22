"""Reconcile and publish committed records.

A publisher holds its store's publication turn throughout and the records
locks only while it inspects or installs local state. Fetches, pushes and
the checkouts used to prepare a replay never hold a records lock. While a
turn is held, other writers can only append commits to the local branch.
"""

from __future__ import annotations

import heapq
import re
import tempfile
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from agent_records_core import (
  GIT_TIMEOUT, LOCK_BUDGET, LOG_LINE_RE, PUSH_TIMEOUT, RecordsError,
  active_hook, allowed_path, check_index_lock, copy_signing_config,
  file_bytes, git, git_path, journal_path, log_line_time, operation_state,
  parse_time, publication_turn, push_enabled, read_marker, record_locks,
  recover_install, release_locks, state_encode, status, write_journal,
)


INSTALL = "Sync records"
EXPIRY = re.compile(r"^expires: (.*)$", re.MULTILINE)


class ReplayRefusal(RecordsError):
  """A conflict in the histories that the next publisher will also hit."""

  def __init__(self, message, task_path=None):
    super().__init__(message, 5)
    self.task_path = task_path


class LostRace(RecordsError):
  """Upstream advanced after the final candidate was prepared."""


class InstallFailure(RecordsError):
  """The local checkout could not be moved to the reconciled commits."""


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


def remote_tip(root, timeout):
  """Fetch the upstream commit without moving any ref.

  The caller does not hold this store's publication turn.
  """
  target = upstream(root)
  tip = git(root, "ls-remote", "--exit-code", target.remote, target.ref,
            timeout=timeout)[1].split()[0]
  if git(root, "cat-file", "-e", tip + "^{commit}", check=False)[0]:
    git(root, "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune",
        "--no-recurse-submodules", "--refmap=", target.remote, target.ref,
        timeout=timeout)
  return tip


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
    raise ReplayRefusal("cannot reconcile non-linear records history")


def journals(root, commits):
  # Read the message itself: Git's trailer parser follows user settings.
  return re.findall(r"^Records-Journal: (\S+)$", git(
    root, "log", "--format=%B", commits)[1], re.MULTILINE)


def check_changelog_first(side, changes):
  """A failed transfer can leave both commits pending across invocations."""
  code, tip, _ = git(changes, "rev-parse", "--verify", "@{upstream}",
                     check=False)
  pending = journals(changes, "HEAD" if code else tip.strip() + "..HEAD")
  if pending:
    local = (side.tip or side.target.tracking) + ".." + side.head
    shared = set(pending).intersection(journals(side.root, local))
    if shared:
      raise RecordsError("pending changelog for journal " +
                         ", ".join(sorted(shared)) + ". Run "
                         "agent-changelog --agent ID sync first.", 3)


def archived(root, ident, paths, base, head, tip):
  """The archived path when only upstream moved this task there, else None.

  Accept exactly one unrenamed move, in one upstream commit.
  """
  live = {path for path in paths if not path.startswith("archive/")}
  if len(live) != 1 or paths != live | {"archive/" + path for path in live}:
    return None
  found = [[path for path in git(root, "ls-tree", "-r", "--name-only", "-z",
                                 rev)[1].split("\0")
            if task_id(path) == ident] for rev in (base, head, tip)]
  moved = "archive/" + next(iter(live))
  local, remote = (git(
    root, "log", "--format=%H", "--no-renames", "--diff-filter=AD",
    base + ".." + end, "--", *live, moved)[1].split() for end in (head, tip))
  return moved if (found == [[*live], [*live], [moved]] and not local and
                   len(remote) == 1) else None


def overlap(root, kind, base, head, tip):
  """Return paths changed on both sides, and local paths archived upstream."""
  # A prior hand cherry-pick can leave one operation on both sides under
  # different commit IDs. Never insert the same journalled log twice.
  trailers = journals(root, head + "..." + tip)
  if len(trailers) != len(set(trailers)):
    raise ReplayRefusal("duplicate records journal in diverged history")
  local = changed(root, base + ".." + head)
  remote = changed(root, base + ".." + tip)
  shared = local & remote
  moves = {}
  # Git can merge two allocations with identical .next-id edits silently.
  # Check identities across the live and archived namespaces first.
  if kind == "tasks":
    ids = ({task_id(p) for p in local} & {task_id(p) for p in remote}) - {None}
    for ident in sorted(ids):
      paths = {p for p in local | remote if task_id(p) == ident}
      known = [p for p in sorted(paths) if not git(
        root, "cat-file", "-e", base + ":" + p, check=False)[0]]
      if len(paths) != 1 and known:
        path = archived(root, ident, paths, base, head, tip)
        if not path:
          raise ReplayRefusal("task " + ident + " was moved on one side "
                              "while the other changed it. Coordinate a "
                              "repair that keeps both.")
        moves[known[0]] = path
      elif len(paths) != 1 or not known:
        raise ReplayRefusal("duplicate task ID or conflicting move " + ident +
                            ". See docs/records.md to renumber a local "
                            "allocation.")
  for path in local:
    if not allowed_path(path, kind) or path in (
        "README.md", ".agent-records", ".gitignore"):
      raise ReplayRefusal("cannot replay non-record path: " + path)
  for path in shared:
    if not task_id(path):
      raise ReplayRefusal("both sides changed " + path)
  return shared, moves


def task_log(root, rev, path):
  text = git(root, "show", rev + ":" + path)[1]
  prefix, marker, log = text.partition("\n## Log\n")
  if (not marker or "\n\n" not in prefix or "\ufffd" in text or
      not text.endswith("\n")):
    raise ReplayRefusal("conflicting task edits: " + path)
  return prefix + marker, [line + "\n" for line in log.split("\n")[:-1]]


def insertions(path, original, lines):
  """Match every original line in order, including repeated occurrences."""
  added = {}
  index = 0
  for line in lines:
    if index < len(original) and line == original[index]:
      index += 1
    elif LOG_LINE_RE.fullmatch(line):
      added.setdefault(index, []).append(line)
    else:
      raise ReplayRefusal("conflict outside appended log lines: " + path)
  if index != len(original):
    raise ReplayRefusal("conflicting task edits: " + path, path)
  return added


def only_renewed(old, new):
  """Whether two document prefixes differ at most in the claim's expiry."""
  (old, body), (new, other) = (text.split("\n\n", 1) for text in (old, new))
  return body == other and EXPIRY.sub("", old) == EXPIRY.sub("", new)


def merged_prefix(path, base, local, remote):
  """Only concurrent expiry renewals may change both headers."""
  conflict = ReplayRefusal("conflicting task edits: " + path, path)
  headers, bodies = zip(*(text.split("\n\n", 1)
                          for text in (base, local, remote)))
  if len(set(bodies)) != 1:
    raise conflict
  if local == base:
    return remote
  if remote == base:
    return local

  # Compare the rest byte for byte, including field order and extensions.
  if (any(len(EXPIRY.findall(h)) != 1 for h in headers) or
      len({EXPIRY.sub("", h) for h in headers}) != 1):
    raise conflict
  try:
    ours, theirs = (parse_time(EXPIRY.search(h)[1]) for h in headers[1:])
  except RecordsError as exc:
    raise conflict from exc
  return local if ours > theirs else remote


def merged_log(root, path, base, tip, commit, moved=None):
  """Merge headers and concurrent insertions without reordering either log.

  With moved, upstream closed the task there: keep that document whole and
  add only lines appended to the end of the log. A closed task has no claim,
  so drop the renewal that comes with its owner's own log line.
  """
  prefix, original = task_log(root, base, path)
  old_prefix, before = task_log(root, commit + "^", path)
  local_prefix, local = task_log(root, commit, path)
  remote_prefix, remote = task_log(root, tip, moved or path)
  if not insertions(path, before, local) and local_prefix == old_prefix:
    raise ReplayRefusal("conflicting task edits: " + path)
  if moved:
    insertions(path, original, remote)
    renewal = re.match(rf"Log {task_id(path)} by \S+\n", git(
      root, "log", "-1", "--format=%B", commit)[1])
    if (set(insertions(path, before, local)) == {len(before)} and
        (local_prefix == old_prefix or
         renewal and only_renewed(old_prefix, local_prefix))):
      return "".join([remote_prefix, *remote,
                      *local[len(original):]]).encode()
    raise ReplayRefusal(path + " was moved to " + moved + " upstream, and "
                        "local commits do more than append to its log. "
                        "Coordinate a repair that keeps the closure.")
  result = [merged_prefix(path, prefix, local_prefix, remote_prefix)]
  # A prior rejected retry can leave new lines *between* base lines.
  # Merge each gap separately so the base never moves or appears twice.
  theirs = insertions(path, original, remote)
  ours = insertions(path, original, local)
  for index, line in enumerate(original + [""]):
    if index in theirs or index in ours:
      # Compare only the next lines, upstream first on ties. Clock skew
      # and explicit requeue can put an older line after a newer one.
      result.extend(heapq.merge(theirs.get(index, ()), ours.get(index, ()),
                                key=log_line_time))
    result.append(line)
  return "".join(result).encode()


class Requeue(NamedTuple):
  agent: str
  commit: str
  onto: str


def requeued_log(root, path, base, tip, request):
  """Carry only the caller's original log line onto a reviewed revision."""
  task = task_id(path)
  commit = request.commit
  message = git(root, "log", "-1", "--format=%B", commit)[1].rstrip()
  subject = f"Log {task} by {request.agent}"
  journal = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
  if (not task or path.startswith("archive/") or not re.fullmatch(
      re.escape(subject) + r"\n\nRecords-Journal: " + journal, message) or
      git(root, "diff", "--summary", base, commit)[1]):
    raise RecordsError("requeue requires your own journalled task log", 5)
  prefix, before = task_log(root, base, path)
  local_prefix, local = task_log(root, commit, path)
  line = LOG_LINE_RE.fullmatch(local[-1]) if local else None
  if (prefix != local_prefix or local[:-1] != before or
      not line or line["actor"] != request.agent):
    raise RecordsError("requeue requires one unchanged log append by you", 5)
  remote_prefix, remote = task_log(root, tip, path)
  return (remote_prefix + "".join(remote) + local[-1]).encode()


def replay(root, work, kind, base, head, tip, timeout, requeue=None,
           since=None):
  """Restore disjoint edits verbatim, never silently drop a local commit.

  With since, work already holds the local commits up to that one.
  """
  shared, moves = overlap(root, kind, base, head, tip)
  shared |= set(moves)
  copy_signing_config(root, work)
  commits = git(root, "rev-list", "--reverse",
                (since or base) + ".." + head)[1]
  for commit in commits.splitlines():
    paths = changed(root, commit + "^!")
    if not paths:
      raise ReplayRefusal("cannot replay empty commit " + commit)
    if requeue:
      if len(paths) != 1:
        raise RecordsError("requeue requires a single task path", 5)
      shared = paths
    if paths - shared:
      git(work, "restore", "--source=" + commit, "--staged", "--worktree",
          "--", *sorted(paths - shared))
    for path in sorted(paths & shared):
      target = moves.get(path, path)
      if (work / target).is_symlink():
        raise ReplayRefusal("cannot replay a task symlink: " + path)
      data = (requeued_log(root, path, base, tip, requeue) if requeue else
              merged_log(root, path, base, tip, commit, moves.get(path)))
      (work / target).write_bytes(data)
      git(work, "add", "--", target)
    # -C carries the author, timestamp, operation and Records-Journal ID.
    # A duplicate or empty patch fails here instead of disappearing.
    git(work, "commit", "-q", "--cleanup=verbatim", "-C", commit,
        timeout=timeout)


def private_checkout(stack, root, rev):
  """Check out one commit in a temporary repository, away from any lock."""
  work = Path(stack.enter_context(tempfile.TemporaryDirectory()))
  # Only immutable Git objects are shared. Refs, index, checkout and
  # configuration live in the private temporary repository.
  (work / ".git").mkdir()
  (work / ".git/objects").symlink_to(git_path(root, "objects"),
                                    target_is_directory=True)
  fmt = git(root, "rev-parse", "--show-object-format")[1].strip()
  git(work, "init", "--template=", "--object-format=" + fmt, "-q")
  git(work, "config", "core.hooksPath", str(work / ".git/hooks"))
  git(work, "checkout", "-q", "--detach", rev)
  return work


def candidate(stack, root, kind, head, tip, timeout, requeue=None):
  """Build a proposed checkout without mutating the records ref or index."""
  if requeue and (kind != "tasks" or head != requeue.commit or
                  tip != requeue.onto or head == tip):
    raise RecordsError("requeue needs the exact pending HEAD and upstream", 5)
  if head == tip:
    return private_checkout(stack, root, head)
  linear(root, head + "..." + tip)
  code, output, _ = git(root, "merge-base", head, tip, check=False)
  if code:
    raise ReplayRefusal("no shared records history")
  base = output.strip()
  if requeue and (base in (head, tip) or oid(root, head + "^") != base):
    raise RecordsError("requeue requires exactly one divergent commit", 5)
  if base == tip:
    return private_checkout(stack, root, head)
  work = private_checkout(stack, root, tip)
  if base != head:
    replay(root, work, kind, base, head, tip, timeout, requeue)
  return work


def catch_up(root, work, kind, since, head, tip, timeout):
  """Add local commits made after a candidate was built from `since`."""
  linear(root, head + "..." + tip)
  base = git(root, "merge-base", head, tip)[1].strip()
  if base == tip:
    git(work, "checkout", "-q", "--detach", head)
  else:
    replay(root, work, kind, base, head, tip, timeout, since=since)


def validate(views, only=None, touched=None):
  from agent_records_changelog import lint_records
  from agent_records_tasks import lint_tasks

  tasks, changes = views.get("tasks"), views.get("changelog")
  errors = []
  for kind, root in views.items():
    read_marker(root, kind, code=5)
  if tasks and only != "changelog":
    errors.extend(lint_tasks(tasks, changes, touched=touched))
  if changes and only != "tasks":
    errors.extend(lint_records(changes, tasks, touched=touched))
  if errors:
    if any("open record names archived task" in msg or
           ": missing task " in msg for msg in errors):
      errors.append("For linked changes, run sync --both.")
    raise RecordsError("records lint failed: " + "; ".join(errors), 5)


def scope(root, kind, base, head):
  """Records changed since base, or None when all need a check."""
  if git(root, "merge-base", "--is-ancestor", base, head, check=False)[0]:
    return None
  paths = changed(root, base + ".." + head)
  for path in paths:
    record = (path == ".next-id" or task_id(path) if kind == "tasks" else
              path.startswith(("entries/", "mistakes/")) and
              allowed_path(path, kind) and (root / path).is_file())
    if not record:
      return None
  return paths


def recheck(views, moved):
  """Validate records changed since views passed, and all that name them.

  A task closed in one store can invalidate an entry only the other has.
  """
  if None in moved.values():
    validate(views)
    return
  tasks = {task_id(path) for path in moved.get("tasks", ())} - {None}
  named = re.compile("|".join(sorted(tasks)).encode()) if tasks else None
  for kind, root in views.items():
    touched = set(moved.get(kind, ()))
    for path in git(root, "ls-files", "-z")[1].split("\0") if named else ():
      if (task_id(path) if kind == "tasks" else
          path.startswith(("entries/", "mistakes/"))) and named.search(
            file_bytes(root / path) or b""):
        touched.add(path)
    validate(views, kind, touched)


@dataclass
class Publication:
  kind: str
  root: Path
  enabled: bool
  target: Upstream | None = None
  head: str = ""
  proposed: str = ""
  tip: str = ""
  delivery: str = "delivery unknown"

  def same_upstream(self):
    if upstream(self.root) != self.target:
      raise RecordsError("records upstream changed", 5)

  def delivered(self, ident):
    """Whether upstream is known to hold this operation's commit.

    Another publisher may have sent it, possibly replayed as a new commit.
    Require its journal among the commits upstream gained since it was
    made. Only refs are read, so this needs no records lock.
    """
    return ident in journals(self.root, self.head + "^.." +
                             self.target.tracking)

  def can_requeue(self, agent, path):
    """Offer recovery only if the same checks accept this pending log."""
    if not agent or not path or self.kind != "tasks":
      return False
    try:
      pending = self.tip + ".." + self.head
      if (git(self.root, "rev-list", pending)[1].splitlines() != [self.head] or
          changed(self.root, pending) != {path}):
        return False
      requeued_log(self.root, path, self.head + "^", self.tip,
                   Requeue(agent, self.head, self.tip))
      return True
    except (RecordsError, OSError):
      return False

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
      if reason in ("[rejected] (fetch first)",
                    "[rejected] (non-fast-forward)"):
        if retry:
          return False
        raise LostRace("git push: " + reason, 3)
      raise RecordsError("git push: " + reason, 3)
    raise RecordsError("git push failed: " + err.strip(), 3)

  def report(self):
    delivery = self.delivery if self.enabled else "push disabled"
    text = f"{self.kind}: {delivery}, local commit {self.head}"
    if self.tip:
      text += ", fetched upstream " + self.tip
    if self.proposed and self.head != self.proposed:
      text += ", proposed " + self.proposed
    return text


def install(sides, views, agent):
  """Move clean checkouts to their proposed commits under write locks.

  Every journal is written before any store changes and removed after all
  have, so recovery settles linked stores together. See recover_install.
  """
  sides = [side for side in sides if side.head != side.proposed]
  installs = []
  ident = str(uuid.uuid4())
  try:
    for side in sides:
      pair = next((other for other in sides if other is not side), None)
      names = git(side.root, "diff", "--name-only", "--no-renames", "-z",
                  side.head, side.proposed)[1].split("\0")
      installs.append((side.root, {
        "id": ident, "operation": INSTALL, "agent": agent,
        "head": side.head, "installed": side.proposed,
        "pair": pair and {"root": str(pair.root.resolve()),
                          "head": pair.head, "installed": pair.proposed},
        "status": status(side.root),
        "paths": {name: {
          "pre": state_encode(file_bytes(side.root / name)),
          "post": state_encode(file_bytes(views[side.kind] / name))}
          for name in names if name}}))
    try:
      for root, journal in installs:
        write_journal(root, journal)
      for side in sides:
        git(side.root, "read-tree", "-m", "-u", side.head, side.proposed)
        # Update only the branch we inspected, conditional on its exact old
        # tip. Never reset over a concurrent writer's edits.
        git(side.root, "update-ref", "-m", INSTALL, side.target.branch,
            side.proposed, side.head)
        if (git(side.root, "symbolic-ref", "HEAD")[1].strip() !=
            side.target.branch or oid(side.root) != side.proposed):
          raise RecordsError("records branch changed during installation", 5)
    except (RecordsError, OSError):
      recover_install([(root, journal) for root, journal in installs
                       if journal_path(root).exists()])
      raise
    for root, _ in installs:
      journal_path(root).unlink()
    for side in sides:
      side.head = side.proposed
      clean(side.root)
  except (RecordsError, OSError) as exc:
    raise InstallFailure(str(exc), 5) from exc


class Publisher:
  """One publication turn over one store, or over both for linked changes."""

  def __init__(self, views, linked, agent, operation, git_timeout,
               push_timeout, requeue):
    # linked: both stores are published, so their remotes must agree.
    self.views, self.linked = views, linked
    self.agent, self.operation = agent or "publisher", operation or "sync"
    self.git_timeout, self.push_timeout = git_timeout, push_timeout
    self.requeue = requeue

  def locked(self, writes=()):
    # A writer killed since our commit may have left a journal behind.
    return record_locks(
      self.views.get("tasks"), self.views.get("changelog"), writes,
      LOCK_BUDGET.get(), self.agent, self.operation, repair=True)

  def reconcile(self, sides):
    """Fetch, then install and validate local commits on the live tips.

    Preparation reads only commits, so it needs no records lock. Commits
    made meanwhile are added under the write lock before installing.
    """
    for side in sides:
      side.same_upstream()
      side.tip = fetch_tip(side.root, side.target, self.git_timeout)
    with self.locked():
      # One instant for both stores: a record may name a task created just
      # before it.
      heads = {kind: oid(root) for kind, root in self.views.items()}
      for side in sides:
        clean(side.root)
        side.same_upstream()
    with ExitStack() as stack:
      checkouts = {}
      for side in sides:
        side.head = heads[side.kind]
        checkouts[side.kind] = candidate(
          stack, side.root, side.kind, side.head, side.tip, self.git_timeout,
          self.requeue)
      for kind, root in self.views.items():
        if kind not in checkouts:
          checkouts[kind] = private_checkout(stack, root, heads[kind])
      validate(checkouts)
      stack.enter_context(self.locked([side.root for side in sides]))
      # Check every side before moving any. A store that is not published
      # here is read in place, as current as the commits being added.
      views = self.views | {side.kind: checkouts[side.kind] for side in sides}
      moved = {kind: scope(root, kind, heads[kind], "HEAD")
               for kind, root in self.views.items()
               if oid(root) != heads[kind]}
      for side in sides:
        clean(side.root)
        side.same_upstream()
        head = oid(side.root)
        if head != side.head:
          if self.requeue:
            raise RecordsError("requeue needs the exact pending HEAD and "
                               "upstream", 5)
          since, side.head = side.head, head
          catch_up(side.root, views[side.kind], side.kind, since, head,
                   side.tip, self.git_timeout)
        side.proposed = oid(views[side.kind])
      if moved:
        recheck(views, moved)
      install(sides, views, self.agent)

  def check_remotes(self, side):
    """Hold a push that would leave the two published stores inconsistent.

    The local copy of the other store can be behind its remote, so read the
    remote. Git cannot push to two repositories at once, so a commit that
    lands there after this check is still possible.
    """
    tip = side.tip or oid(side.root, side.target.tracking)
    if not self.linked or side.proposed == tip:
      return
    # Of task changes, only a closure can invalidate a changelog entry.
    if side.kind == "tasks" and not any(
        path.startswith("archive/") for path in
        changed(side.root, tip + ".." + side.proposed)):
      return
    (kind, root), = (item for item in self.views.items()
                     if item[0] != side.kind)
    if git(root, "rev-parse", "--verify", "@{upstream}", check=False)[0]:
      return
    with ExitStack() as stack:
      views = {side.kind: private_checkout(stack, side.root, side.proposed),
               kind: private_checkout(
                 stack, root, remote_tip(root, self.git_timeout))}
      try:
        recheck(views, {side.kind: scope(views[side.kind], side.kind, tip,
                                         "HEAD")})
      except RecordsError as exc:
        side.delivery = "not delivered"
        raise RecordsError("held, because the published stores would "
                           "disagree: " + str(exc), 3) from exc

  def deliver(self, side, last):
    for attempt in range(2):
      side.same_upstream()
      # Until the last push of a linked change, the remotes may disagree.
      if last:
        self.check_remotes(side)
      if side.send(self.push_timeout, retry=not attempt and not self.requeue):
        return
      self.reconcile([side])


def publish(root, other, push, operation, ident, git_timeout=GIT_TIMEOUT,
            push_timeout=PUSH_TIMEOUT, cross=False, requeue=None, agent=None):
  """Sync or publish once, reconciling at most one stale push per side.

  The caller's commit is complete, so this first ends its records locks.
  Waiting publishers share pushes: each sends every commit made before its
  turn, and one whose commit has already gone returns without a push.
  """
  syncing = operation is None
  sides = []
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
    # Under the caller's locks HEAD is still this operation's own commit.
    for side in sides:
      side.head = side.proposed = oid(side.root)
    release_locks()
    linked = len(views) == 2 and all(push_enabled(push, path)
                                     for path in views.values())
    publisher = Publisher(views, linked, agent, operation, git_timeout,
                          push_timeout, requeue)
    # Turns follow the lock order, tasks before changelog.
    turns = [side.root for side in
             sorted(active, key=lambda side: side.kind != "tasks")]
    with publication_turn(turns, None, publisher.agent, publisher.operation):
      if not syncing:
        for side in active:
          side.target = upstream(side.root)
        if all(side.delivered(ident) for side in active):
          return
      with publisher.locked():
        for side in sides:
          side.head = side.proposed = oid(side.root)
          side.delivery = "not delivered"
        for side in active:
          clean(side.root)
          side.target = upstream(side.root)
        if not syncing and not cross:
          linear(root, sides[0].target.tracking + ".." + sides[0].head)
        if (not cross and kind == "tasks" and sides[0].enabled and other and
            push_enabled(push, other)):
          check_changelog_first(sides[0], other)
        if not syncing and not cross:
          validate(views, kind, scope(
            root, kind, sides[0].target.tracking, sides[0].head))
      # A cross-directory operation must be ready on both sides before
      # publishing either. There is no atomic push across repositories.
      if syncing or cross:
        publisher.reconcile(active)
      code = 3
      for side in active:
        if side.enabled:
          publisher.deliver(side, side is active[-1])
  except Exception as exc:
    # Never let a malformed candidate or an unexpected post-commit error
    # reach the CLI as exit 1 ("records unchanged"). Keep the cause.
    if isinstance(exc, InstallFailure):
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
    if code == 3 and isinstance(exc, LostRace):
      guidance = ("Another writer won the race. Run sync to deliver the "
                  "pending commit. Do not repeat the mutation.")
    elif code == 3 and isinstance(exc, ReplayRefusal):
      guidance = ("Publication for other writers on this checkout is blocked. "
                  "Pause writes and coordinate a repair, then run sync. "
                  "See \"Clear one blocked commit\" in docs/records.md. "
                  "Do not repeat the mutation.")
      if side.can_requeue(agent, exc.task_path):
        guidance += ("\nFor your own single log append, review both tips "
                     "before using agent-task --agent ID requeue COMMIT "
                     "--onto UPSTREAM. See docs/records.md.")
    raise RecordsError(f"{description}: {exc}\n{details}\n{guidance}",
                       code) from exc
