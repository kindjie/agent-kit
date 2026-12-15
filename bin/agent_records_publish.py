"""Reconcile and publish records, releasing locks for independent writes."""

from __future__ import annotations

import fcntl
import re
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from agent_records_core import (
  GIT_TIMEOUT, HELD_LOCKS, LOCAL_PHASE, LOG_LINE_RE, PUSH_TIMEOUT,
  RecordsError, active_hook, locks,
  allowed_path, check_index_lock, copy_signing_config, git, git_path,
  journal_path, log_line_time, operation_state, push_enabled, read_marker,
  status,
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
  head: str = ""
  proposed: str = ""
  tip: str = ""
  delivery: str = "not delivered"

  def guard(self):
    clean(self.root)
    if oid(self.root) != self.head or upstream(self.root) != self.target:
      raise RecordsError("records HEAD or upstream changed", 5)

  def prepare(self, stack, views, timeout):
    self.tip = fetch_tip(self.root, self.target, timeout)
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


def independent_history(root):
  """Keep unsent commits, including failed pairs, on the locked path."""
  code, refs, _ = git(root, "rev-parse", "HEAD", "@{upstream}", check=False)
  if code:
    return False
  head, tip = refs.split()
  return head == tip


@contextmanager
def publication_turn(root, ident, local):
  """Keep writers out while readers can see the committed checkout."""
  path = git_path(root, "records-publishing-" + ident)
  with path.open("xb") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    try:
      local.close()
      # A surviving mutating Git child must keep the notice live.
      token = HELD_LOCKS.set(HELD_LOCKS.get() + (stream.fileno(),))
      try:
        yield
      finally:
        HELD_LOCKS.reset(token)
    finally:
      path.unlink(missing_ok=True)


def publish(root, other, push, operation, ident, git_timeout=GIT_TIMEOUT,
            push_timeout=PUSH_TIMEOUT, cross=False):
  """Sync or publish once, reconciling at most one stale push per side."""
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
    with ExitStack() as stack:
      for side in sides:
        side.head = side.proposed = oid(side.root)
      phase = LOCAL_PHASE.get() if ident and not cross else None
      if phase:
        local, wait, agent = phase
        stack.enter_context(publication_turn(root, ident, local))
      for side in active:
        if syncing or cross:
          clean(side.root)
        side.target = upstream(side.root)
        if syncing or cross:
          side.prepare(stack, views, git_timeout)
        else:
          linear(side.root, side.target.tracking + ".." + side.head)
      if (not cross and kind == "tasks" and sides[0].enabled and other and
          push_enabled(push, other)):
        check_changelog_first(sides[0], other)
      validate(views, None if syncing or cross else kind)
      # A cross-directory operation must be ready on both sides before
      # publishing either. There is no atomic push across repositories.
      for side in active:
        side.guard()
      for index, side in enumerate(active):
        if index:
          side.guard()
        for attempt in range(2):
          # Install before sending. If delivery times out after acceptance,
          # the next sync sees the same commit instead of replaying it.
          code = 5
          if phase and side.head != side.proposed:
            # Only this checkout changes. A writer waiting on a changelog
            # notice can already hold the task lock, so never retake both.
            with locks([root], [root], wait, agent, "install", installing=True):
              side.guard()
              side.install()
          else:
            side.install()
          if not side.enabled:
            break
          code = 3
          if side.send(push_timeout, retry=not attempt):
            break
          side.guard()
          side.prepare(stack, views, git_timeout)
          validate(views)
          side.guard()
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
