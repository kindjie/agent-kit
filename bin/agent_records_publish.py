"""Reconcile and publish committed records.

A publisher holds its store's publication turn throughout and the records
locks only while it inspects or installs local state. Fetches, pushes,
replays and checks read and write Git objects and never hold a records lock.
While a turn is held, other writers can only append commits to the local
branch.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from agent_records_core import (
  GIT_TIMEOUT, LOCK_BUDGET, LOG_LINE_RE, PUSH_RETRY, PUSH_TIMEOUT,
  RecordsError, active_hook, allowed_path, atomic, check_index_lock, comma,
  file_bytes, git, git_path, journal_path, log_line_time, operation_state,
  parse_document, parse_time, pending_seconds, publication_turn,
  push_enabled, read_marker, record_locks, recover_install, release_locks,
  state_encode, status, write_journal,
)
from agent_records_objects import Store


INSTALL = "Sync records"
# The server can also find that the branch moved while it took the push.
STALE = re.compile(
  r"\[rejected\] \((?:fetch first|non-fast-forward)\)|\[remote rejected\] "
  r"\(cannot lock ref .* is at [0-9a-f]+ but expected [0-9a-f]+\)")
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


def task_log(store, rev, path):
  raw = store.read(rev + ":" + path)
  if raw is None:
    raise ReplayRefusal(f"no {path} in commit {rev}")
  text = raw.decode(errors="replace")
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


def merged_log(store, path, base, tip, commit, moved=None):
  """Merge headers and concurrent insertions without reordering either log.

  With moved, upstream closed the task there: keep that document whole and
  add only lines appended to the end of the log. A closed task has no claim,
  so drop the renewal that comes with its owner's own log line.
  """
  prefix, original = task_log(store, base, path)
  old_prefix, before = task_log(store, commit + "^", path)
  local_prefix, local = task_log(store, commit, path)
  remote_prefix, remote = task_log(store, tip, moved or path)
  if not insertions(path, before, local) and local_prefix == old_prefix:
    raise ReplayRefusal("conflicting task edits: " + path)
  if moved:
    insertions(path, original, remote)
    renewal = re.match(rf"Log {task_id(path)} by \S+\n", git(
      store.root, "log", "-1", "--format=%B", commit)[1])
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


def requeued_log(store, path, base, tip, request):
  """Carry only the caller's original log line onto a reviewed revision."""
  root = store.root
  task = task_id(path)
  commit = request.commit
  message = git(root, "log", "-1", "--format=%B", commit)[1].rstrip()
  subject = f"Log {task} by {request.agent}"
  journal = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
  if (not task or path.startswith("archive/") or not re.fullmatch(
      re.escape(subject) + r"\n\nRecords-Journal: " + journal, message) or
      git(root, "diff", "--summary", base, commit)[1]):
    raise RecordsError("requeue requires your own journalled task log", 5)
  prefix, before = task_log(store, base, path)
  local_prefix, local = task_log(store, commit, path)
  line = LOG_LINE_RE.fullmatch(local[-1]) if local else None
  if (prefix != local_prefix or local[:-1] != before or
      not line or line["actor"] != request.agent):
    raise RecordsError("requeue requires one unchanged log append by you", 5)
  remote_prefix, remote = task_log(store, tip, path)
  return (remote_prefix + "".join(remote) + local[-1]).encode()


def replay(store, kind, base, head, tip, timeout, requeue=None, since=None,
           onto=None):
  """Restore disjoint edits verbatim, never silently drop a local commit.

  Return the new commit. With since, onto already holds the local commits
  up to that one.
  """
  root = store.root
  shared, moves = overlap(root, kind, base, head, tip)
  shared |= set(moves)
  parent = onto or tip
  entries = dict(store.tree(parent).entries)
  for commit in git(root, "rev-list", "--reverse",
                    (since or base) + ".." + head)[1].splitlines():
    delta = store.delta(commit)
    if not delta:
      raise ReplayRefusal("cannot replay empty commit " + commit)
    if requeue:
      if len(delta) != 1:
        raise RecordsError("requeue requires a single task path", 5)
      shared = set(delta)
    for path, entry in sorted(delta.items()):
      if path in shared:
        target = moves.get(path, path)
        mode = entries.get(target, ("100644",))[0]
        if mode == "120000":
          raise ReplayRefusal("cannot replay a task symlink: " + path)
        entries[target] = mode, store.add(
          requeued_log(store, path, base, tip, requeue) if requeue else
          merged_log(store, path, base, tip, commit, moves.get(path)))
      elif entry:
        entries[path] = entry
      else:
        entries.pop(path, None)
    parent = store.rewrite(commit, parent, entries, timeout)
  return parent


def candidate(store, kind, head, tip, timeout, requeue=None):
  """Build a proposed commit without moving the records ref or index."""
  root = store.root
  if requeue and (kind != "tasks" or head != requeue.commit or
                  tip != requeue.onto or head == tip):
    raise RecordsError("requeue needs the exact pending HEAD and upstream", 5)
  if head == tip:
    return head
  linear(root, head + "..." + tip)
  code, output, _ = git(root, "merge-base", head, tip, check=False)
  if code:
    raise ReplayRefusal("no shared records history")
  base = output.strip()
  if requeue and (base in (head, tip) or oid(root, head + "^") != base):
    raise RecordsError("requeue requires exactly one divergent commit", 5)
  if base == tip:
    return head
  if base == head:
    return tip
  return replay(store, kind, base, head, tip, timeout, requeue)


def catch_up(store, kind, since, onto, head, tip, timeout):
  """Add local commits made after `onto` was built from `since`."""
  linear(store.root, head + "..." + tip)
  base = git(store.root, "merge-base", head, tip)[1].strip()
  if base == tip:
    return head
  return replay(store, kind, base, head, tip, timeout, since=since, onto=onto)


def record_path(path, kind):
  """Whether lint can check this file apart from the rest of its store."""
  return (path == ".next-id" or bool(task_id(path)) if kind == "tasks" else
          path.startswith(("entries/", "mistakes/")) and
          allowed_path(path, kind))


def links(raw):
  """What other records rely on in a task: its state and related tasks."""
  from agent_records_tasks import CLOSED
  try:
    fields = parse_document(raw.partition(b"\n\n")[0] + b"\n\n")[0]
    return fields["status"] in CLOSED, set(comma(fields.get("related", "")))
  except (AttributeError, KeyError, ValueError, RecordsError):
    return None


def naming(store, commit, tasks):
  """Records that contain any of these task IDs."""
  if not tasks:
    return set()
  words = [word for ident in sorted(tasks) for word in ("-e", ident)]
  code, out, err = git(store.root, "grep", "-l", "-z", "-F", *words, commit,
                       "--", "*.md", check=False)
  if code not in (0, 1):
    raise RecordsError("git grep failed: " + err.strip(), 5)
  return {name.partition(":")[2] for name in out.split("\0")[:-1]}


def check(stores, new, old=None):
  """Validate the records at the commits `new`.

  Given the commits `old` that passed, check only what differs and what
  names a task whose state changed: nothing else can have become invalid.
  Without old, or if another kind of file differs, check every record.
  """
  from agent_records_changelog import lint_records
  from agent_records_tasks import lint_tasks, task_paths_in

  trees = {kind: stores[kind].tree(commit) for kind, commit in new.items()}
  before = {kind: stores[kind].tree(commit)
            for kind, commit in (old or {}).items()}
  touched = {kind: trees[kind].changed(tree) for kind, tree in before.items()}
  full = not old or any(
    not record_path(path, kind) or
    kind == "changelog" and path not in trees[kind].entries
    for kind, paths in touched.items() for path in paths)
  errors = []
  for kind, tree in trees.items():
    root = stores[kind].root
    allowed = read_marker(root, kind, 5, tree.get(
      ".agent-records", b"")).get("allow", [])
    errors.extend("unexpected tracked path: " + path for path in tree.entries
                  if full and not allowed_path(path, kind) and not any(
                    path == item or path.startswith(item.rstrip("/") + "/")
                    for item in allowed))
  if full:
    for tree in trees.values():
      tree.load()
  else:
    moved = {task_id(path) for path in touched.get("tasks", ())
             if path in before["tasks"].entries and
             links(before["tasks"].get(path)) != links(
               trees["tasks"].get(path))} - {None}
    for kind, commit in new.items():
      touched.setdefault(kind, set()).update(
        path for path in naming(stores[kind], commit, moved)
        if record_path(path, kind))
  tasks = stores["tasks"].root if "tasks" in new else None
  if tasks and (full or touched["tasks"]):
    if ".next-id" not in trees["tasks"].entries:
      errors.append("invalid .next-id")
    errors.extend(lint_tasks(
      tasks, overrides=trees["tasks"], check_layout=False,
      touched=None if full else touched["tasks"],
      paths=task_paths_in(tasks, trees["tasks"])))
  if "changelog" in new and (full or touched["changelog"]):
    errors.extend(lint_records(
      stores["changelog"].root, tasks, None if full else touched["changelog"],
      trees))
  for tree in trees.values():
    tree.loaded = {}
  if errors:
    if any("open record names archived task" in msg or
           ": missing task " in msg for msg in errors):
      errors.append("For linked changes, run sync --both.")
    raise RecordsError("records lint failed: " + "; ".join(errors), 5)


class Checked:
  """The last commits of these stores that passed a check together.

  A local cache in the first store's Git directory. Losing it costs one full
  check. Changed lint rules make it stale.
  """

  def __init__(self, stores):
    self.stores = stores
    here = Path(__file__).resolve().parent
    self.rules = hashlib.sha256(b"".join(
      (here / f"agent_records_{name}.py").read_bytes() for name in
      ("core", "tasks", "changelog", "objects", "publish"))).hexdigest()

  def path(self):
    return git_path(next(iter(self.stores.values())).root, "records.checked")

  def load(self):
    try:
      data = json.loads(self.path().read_bytes())
      commits = data["commits"]
      if data["rules"] != self.rules or set(commits) != set(self.stores):
        return None
      for kind, commit in commits.items():
        self.stores[kind].tree(commit)
      return commits
    except (OSError, ValueError, KeyError, TypeError, RecordsError):
      return None

  def save(self, commits):
    try:
      atomic(self.path(), json.dumps({
        "rules": self.rules, "commits": commits}).encode())
    except OSError:
      pass  # The next publisher checks everything.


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
      with closing(Store(self.root)) as store:
        requeued_log(store, path, self.head + "^", self.tip,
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
      if STALE.fullmatch(reason):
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


def install(sides, stores, agent):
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
      tree = stores[side.kind].tree(side.proposed)
      names = tree.changed(stores[side.kind].tree(side.head))
      installs.append((side.root, {
        "id": ident, "operation": INSTALL, "agent": agent,
        "head": side.head, "installed": side.proposed,
        "pair": pair and {"root": str(pair.root.resolve()),
                          "head": pair.head, "installed": pair.proposed},
        "status": status(side.root),
        "paths": {name: {
          "pre": state_encode(file_bytes(side.root / name)),
          "post": state_encode(tree.get(name))}
          for name in sorted(names)}}))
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
    self.stores = {kind: Store(views[kind]) for kind in
                   ("tasks", "changelog") if kind in views}
    self.checked = Checked(self.stores)
    self.agent, self.operation = agent or "publisher", operation or "sync"
    self.git_timeout, self.push_timeout = git_timeout, push_timeout
    self.requeue = requeue

  def close(self):
    for store in self.stores.values():
      store.close()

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
    for side in sides:
      side.head = heads[side.kind]
      side.proposed = candidate(
        self.stores[side.kind], side.kind, side.head, side.tip,
        self.git_timeout, self.requeue)
    new = heads | {side.kind: side.proposed for side in sides}
    check(self.stores, new, self.checked.load())
    self.checked.save(new)
    # Check every side before moving any.
    with self.locked([side.root for side in sides]):
      latest = {kind: oid(root) for kind, root in self.views.items()}
      for side in sides:
        clean(side.root)
        side.same_upstream()
        head = latest[side.kind]
        if head != side.head:
          if self.requeue:
            raise RecordsError("requeue needs the exact pending HEAD and "
                               "upstream", 5)
          since, side.head = side.head, head
          side.proposed = catch_up(
            self.stores[side.kind], side.kind, since, side.proposed, head,
            side.tip, self.git_timeout)
      latest |= {side.kind: side.proposed for side in sides}
      if latest != new:
        check(self.stores, latest, new)
        self.checked.save(latest)
      install(sides, self.stores, self.agent)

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
    other = remote_tip(root, self.git_timeout)
    try:
      check(self.stores, {side.kind: side.proposed, kind: other},
            {side.kind: tip})
    except RecordsError as exc:
      side.delivery = "not delivered"
      raise RecordsError("held, because the published stores would "
                         "disagree: " + str(exc), 3) from exc

  def deliver(self, side, last):
    """Push, and while other machines win the race, reconcile and retry.

    Only publishers wait for this turn, and their commits ride along.
    """
    limit = time.monotonic() + pending_seconds(
      os.environ.get("AGENT_RECORDS_PUSH_RETRY", PUSH_RETRY))
    retry = not self.requeue
    while True:
      side.same_upstream()
      # Until the last push of a linked change, the remotes may disagree.
      if last:
        self.check_remotes(side)
      if side.send(self.push_timeout, retry):
        return
      self.reconcile([side])
      retry = time.monotonic() < limit


def publish(root, other, push, operation, ident, git_timeout=GIT_TIMEOUT,
            push_timeout=PUSH_TIMEOUT, cross=False, requeue=None, agent=None):
  """Sync or publish once, reconciling stale pushes for a bounded time.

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
    with (closing(publisher), publication_turn(
        turns, None, publisher.agent, publisher.operation)):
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
        heads = {k: oid(path) for k, path in views.items()}
      if not syncing and not cross:
        check(publisher.stores, heads,
              {kind: oid(root, sides[0].target.tracking)})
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
