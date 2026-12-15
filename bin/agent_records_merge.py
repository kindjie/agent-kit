"""Read-only PR confirmation and local record correlation for records hooks."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from agent_records_core import (
  RecordsError, comma, parse_record_date, parse_time, read_registry, state_path,
)

WINDOW = 300
LIMIT = 30
FIELDS = "number,url,state,headRefName,mergedAt"
VALUE_FLAGS = ("-A", "--author-email", "-b", "--body", "-F", "--body-file",
               "-t", "--subject", "--match-head-commit", "-R", "--repo")
FLAGS = ("-d", "--delete-branch", "-m", "--merge", "-s", "--squash",
         "-r", "--rebase", "--admin", "--auto")
PULL_URL = re.compile(r"https://github\.com/([\w-]+/[\w.-]+)/pull/([1-9]\d*)/?",
                      re.I | re.ASCII)


class Request(NamedTuple):
  selector: str
  repo: str
  auto: bool


def completed(payload, provider, request):
  """Provider completion is necessary. Only the PR can confirm a merge."""
  if payload.get("error") or payload.get("tool_target_is_remote"):
    return False
  if provider == "agy":
    # The adapter has already checked the event, conversation and tool.
    return payload.get("result", "").splitlines()[:1] == [
      "Command exited with code 0."]
  if (payload.get("hook_event_name") != "PostToolUse" or
      payload.get("tool_name") != "Bash"):
    return False
  result = payload.get("tool_response")
  if isinstance(result, dict):
    if (result.get("interrupted") or result.get("backgroundTaskId") or
        result.get("error") or result.get("exitCode", 0) != 0 or
        result.get("exit_code", 0) != 0):
      return False
    if provider == "claude" and result.get("interrupted") is not False:
      return False
    if provider == "codex" and result.get("exit_code") != 0:
      return False
    return True
  if provider != "codex" or not isinstance(result, str):
    return False
  # Codex unified exec gives hooks raw output even on nonzero exit.
  if not request.auto and re.search(r"already (?:been )?merged", result, re.I):
    return False
  return not re.search(r"(?im)^[ \t]*(?:GraphQL:|HTTP [45]|fatal:|error[: ]|"
                       r"failed |could not |gh:|usage:|no pull requests found|"
                       r"(?:[^\s:]+: )?command not found: gh|"
                       r"exit (?:code|status):? [1-9]|"
                       r"process exited with code [1-9])|"
                       r"not mergeable", result)


def parse_args(words):
  selector = repo = ""
  auto = False
  args = iter(words)
  for word in args:
    flag, sep, value = word.partition("=")
    if (word in FLAGS or re.fullmatch(r"-[dmsr]+", word) or
        (flag in FLAGS and value in ("true", "false"))):
      if flag == "--auto":
        auto = value != "false"
      continue
    if flag in VALUE_FLAGS:
      value = value if sep else next(args, "")
      if not value:
        return None
      if flag in ("-R", "--repo"):
        if repo:
          return None
        repo = value.lower().removeprefix("github.com/")
        if not re.fullmatch(r"[\w-]+/[\w.-]+", repo):
          return None
    elif word.startswith("-") or selector or word.split() != [word]:
      # Includes --disable-auto, which does not request a merge.
      return None
    else:
      selector = word
  # The post-command branch may have changed after deleting the head.
  return Request(selector, repo, auto) if selector else None


def quiet_cd(payload, provider):
  """The last command's status cannot establish that cd succeeded."""
  if provider == "agy":
    output = payload.get("result", "").partition("\n")[2]
    return output.strip() in ("", "No output.")
  result = payload.get("tool_response")
  if isinstance(result, dict):
    return result.get("stderr", result.get("output")) == ""
  return isinstance(result, str) and not result.strip()


def usable_directory(path):
  # Logical and physical cd can disagree across a symlink followed by '..'.
  return (os.path.isdir(path) and os.access(path, os.X_OK) and
          os.path.samefile(path, os.path.abspath(path)))


def target(command, cwd, payload, provider):
  """One literal merge, optionally after a plain cd on its own line."""
  if not usable_directory(cwd):
    return None
  lines = command.strip(" \t\n").split("\n")
  if len(lines) == 2:
    cd = re.fullmatch(r"cd[ \t]+((?:~/)?[\w./-]+)[ \t]*", lines[0])
    if not cd or cd[1].startswith("-") or not quiet_cd(payload, provider):
      return None
    path = os.path.expanduser(cd[1])
    if os.environ.get("CDPATH") and not path.startswith(("/", "./", "../")):
      return None
    dest = Path(cwd, path)
    if not usable_directory(dest):
      return None
    cwd = str(dest)
  elif len(lines) != 1:
    return None
  # Reject shell syntax even inside quoted values. Only split literal args.
  if not re.fullmatch(r"[ \t]*gh[ \t]+pr[ \t]+merge[ \t]+"
                      r"""[\w./:@%+'",= \t-]+""", lines[-1]):
    return None
  # zsh can expand a leading '=' before gh runs. Mask quoted spans before
  # shlex removes the distinction. The allowlist above excludes escapes.
  plain = re.sub(r"""(?:'[^']*'|"[^"]*")""", "_", lines[-1])
  if re.search(r"[ \t]=", plain):
    return None
  try:
    request = parse_args(shlex.split(lines[-1])[3:])
  except ValueError:
    return None
  return (request, cwd) if request else None


def run(cwd, deadline, *args, timeout=2.5):
  remaining = min(timeout, deadline - time.monotonic())
  if remaining <= 0:
    return ""
  try:
    return subprocess.run(
      args, cwd=cwd, timeout=remaining, text=True, errors="replace",
      stdin=subprocess.DEVNULL, capture_output=True, check=True,
      env=dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
               GIT_OPTIONAL_LOCKS="0")).stdout
  except (OSError, subprocess.SubprocessError):
    return ""


def repository(cwd, deadline):
  """Identify the checkout's origin for record matching and sweeps."""
  if not shutil.which("gh"):
    return None
  remote = run(cwd, deadline, "git", "remote", "get-url", "origin").strip()
  match = re.fullmatch(r"(?:https://|(?:ssh://)?git@)github\.com[:/]"
                       r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", remote, re.I)
  return match[1].lower() if match else None


def checkout(cwd, requested, deadline, *, from_url=False):
  """Return an exact checkout or a qualified key and possible redirects.

  A same-name origin is only a candidate until confirmed by GitHub.
  """
  repo = repository(cwd, deadline)
  if repo == requested:
    return cwd, repo, {}
  name = requested.split("/")[1]
  candidates = {}
  # A PR URL can reflect a change of both owner and repository name.
  if repo and (from_url or repo.endswith("/" + name)):
    candidates[repo] = cwd
  keys = read_registry(state_path("repo-keys.json"))["keys"]
  for key, path in keys.items():
    if time.monotonic() >= deadline:
      break
    if key.lower() != name and Path(path).name.lower() != name:
      continue
    origin = repository(path, deadline)
    if origin == requested:
      return path, requested, {}
    if origin:
      candidates.setdefault(origin, path)
  return None, requested, candidates


def redirect_candidate(candidates, requested, deadline, *, pending_view=True):
  """Disambiguate competing origins while keeping a single PR state query."""
  for index, (origin, path) in enumerate(candidates.items(), 1):
    if time.monotonic() >= deadline:
      break
    # The final candidate can be verified by the PR URL itself.
    if pending_view and index == len(candidates):
      return path, origin
    raw = run(path, deadline, "gh", "repo", "view", "github.com/" + origin,
              "--json", "nameWithOwner", timeout=3)
    try:
      data = json.loads(raw)
    except ValueError:
      continue
    if (isinstance(data, dict) and
        data.get("nameWithOwner", "").lower() == requested):
      return path, origin
  return None, None


def canonical_repo(pr):
  """Take the canonical repository from gh's PR URL."""
  if not isinstance(pr, dict) or type(pr.get("number")) is not int:
    return None
  url = PULL_URL.fullmatch(str(pr.get("url")))
  if url and url[2] == str(pr["number"]):
    return url[1].lower()
  return None


def lookup(cwd, deadline, repo, request):
  """Return confirmed rows, distinguishing a failed query from no matches."""
  args = ["--json", FIELDS]
  if repo:
    args = ["--repo", "github.com/" + repo, *args]
  if request is None:
    args = ["list", "--state", "merged", "--limit", str(LIMIT), *args]
  else:
    selector = request.selector
    explicit = {request.repo} if request.repo else set()
    if "://" in selector:
      url = PULL_URL.fullmatch(selector)
      if not url:
        return []
      explicit.add(url[1].lower())
      selector = url[2]
    if not selector or selector.startswith("-"):
      return []
    args = ["view", selector, *args]
  try:
    data = json.loads(run(cwd, deadline, "gh", "pr", *args, timeout=8))
  except ValueError:
    return None
  if request is None:
    if not isinstance(data, list):
      return None
    rows = data[:LIMIT]
    # A single pinned list cannot span multiple repositories.
    if len({canonical_repo(pr) for pr in rows} - {None}) > 1:
      return None
    return rows
  canonical = canonical_repo(data)
  if not canonical or not explicit.issubset({repo, canonical}):
    return []
  expected = data.get("number" if selector.isdecimal() else "headRefName")
  return [data] if str(expected) == selector else []


def worktrees(cwd, deadline):
  raw = run(cwd, deadline, "git", "worktree", "list", "--porcelain", "-z")
  paths = {}
  for block in raw.split("\0\0"):
    fields = dict(field.split(" ", 1) for field in block.split("\0")
                  if " " in field)
    branch = fields.get("branch", "")
    if branch.startswith("refs/heads/") and "worktree" in fields:
      paths[branch[11:]] = fields["worktree"]
  return paths


def leftovers(path, deadline):
  if not path:
    return ""
  raw = run(path, deadline, "git", "-c", "core.fsmonitor=false", "status",
            "--porcelain=v1", "-z", "--no-renames", "--ignore-submodules=all",
            timeout=.5)
  files = [item[3:][:96] for item in raw.rstrip("\0").split("\0")[:3] if item]
  if files:
    label = json.dumps(path[:160])
    return f"Worktree {label} has leftovers {json.dumps(files)}"
  return ""


def timestamp(value, parser=parse_time):
  try:
    return parser(value).timestamp()
  except (RecordsError, TypeError):
    return 0


def eligible(tasks, entries, ids, deadline):
  held = {}
  for task in tasks:
    if time.monotonic() >= deadline:
      return {}, [], []
    if (task.get("status") in ("in-progress", "in-review", "blocked") and
        timestamp(task.get("expires", "")) > time.time() and
        (task.get("owner") in ids or
         ids.intersection(comma(task.get("helpers", ""))))):
      held[task["id"]] = task
  owned, here = [], []
  for row in entries:
    if time.monotonic() >= deadline:
      return {}, [], []
    fields = row["fields"]
    if fields.get("status") != "open":
      continue
    here.append(row)
    linked = held.keys() & set(comma(fields.get("tasks", "")))
    if fields.get("agent") in ids or linked:
      owned.append(row)
  return held, owned, here


def direct(cwd, request, ids, deadline, listing):
  """Select the records and checkout for one PR lookup."""
  url = PULL_URL.fullmatch(request.selector)
  requested = request.repo or (url[1].lower() if url else "")
  pulls = None
  if not requested:
    # Bare merge and view share gh's PR finder. Resolve in the merge
    # directory before selecting records: GH_REPO, a configured default
    # or gh's remote selection can all point away from origin.
    pulls = lookup(cwd, deadline, None, request)
    if not pulls or pulls[0].get("state") != "MERGED":
      return None
    requested = canonical_repo(pulls[0])
  path, repo, alternatives = checkout(cwd, requested, deadline,
                                      from_url=bool(url or pulls))
  if not repo or not os.path.isdir(path or cwd):
    return None

  def records(path):
    scope = ["--here"] if path else []
    scope.extend(["--repo", requested])
    tasks = listing("agent-task", ["list", *scope], path or cwd, "tasks",
                    deadline)
    args = ["list", "--open", "--machine", *scope]
    rows = listing("agent-changelog", args, path or cwd, "records", deadline)
    if not path:
      # Only the exact qualified key is meaningful outside a checkout.
      tasks = [t for t in tasks if requested in comma(t.get("repos", ""))]
      rows = [r for r in rows
              if requested in comma(r["fields"].get("repos", ""))]
    held, owned, _ = eligible(tasks, rows, ids, deadline)
    return held, owned

  if not path:
    held, owned = records(None)
    if held or owned:
      if pulls is None:
        pulls = lookup(cwd, deadline, requested, request)
        if not pulls or pulls[0].get("state") != "MERGED":
          return None
      # A qualified claim alone must not mask a linked local entry.
      if any(correlate(pulls[0], None, held, owned, False, deadline)):
        return None, held, owned, pulls
      requested = canonical_repo(pulls[0])

  if not path:
    path, repo = redirect_candidate(
      alternatives, requested, deadline, pending_view=pulls is None)
    if not path:
      return None
  held, owned = records(path)
  if not held and not owned:
    return None
  if pulls is None:
    pulls = lookup(path, deadline, repo, request)
  return path, held, owned, pulls


def mentions(text, value, *, url=False):
  # Most entries have no occurrence. Avoid a boundary regex over every
  # byte of every entry for each of the 30 PRs in a sweep.
  if url:
    text, value = text.lower(), value.lower()
  if value not in text:
    return False
  # A full stop in a URL or path may also be sentence punctuation.
  return re.search(r"(?<![\w./-])" + re.escape(value) +
                   r"(?=$|[\s,;)\]>\"']|[/.]+(?=$|[\s,;)\]>\"']))",
                   text)


def correlate(pr, path, held, entries, sweep, deadline=float("inf")):
  branch = pr["headRefName"]
  stamp = pr["mergedAt"].replace("Z", "+00:00")
  when = datetime.fromisoformat(stamp).timestamp()
  if not sweep and not -30 <= time.time() - when <= WINDOW:
    return [], []
  paths = [path] if path else []
  if path and path.startswith(str(Path.home()) + "/"):
    paths.append("~" + path[len(str(Path.home())):])
  numbers = {int(n) for n in re.findall(r"(?<![a-z0-9])t-?(\d+)", branch, re.I)}

  def task_branch(ident):
    return (bool(numbers) and re.fullmatch(r"T-\d+", ident) and
            int(ident[2:]) in numbers)

  def predates_merge(fields):
    return (not sweep or
            0 < timestamp(fields.get("date"), parse_record_date) <= when)

  def matches(fields, keys):
    if fields.get("branch"):
      return fields["branch"] == branch
    text = " ".join(fields.get(k, "") for k in keys)
    return (mentions(text, pr["url"], url=True) or
            any(mentions(text, token) for token in paths) or
            "/" in branch and mentions(text, branch))

  tasks, records, scratch = set(), [], []
  for row in entries:
    if time.monotonic() >= deadline:
      return [], []
    fields = row["fields"]
    keys = ("location", "why", "notes", "cleanup-how", "cleanup-when")
    linked = [t for t in comma(fields.get("tasks", ""))
              if re.fullmatch(r"T-\d+", t)]
    match = (matches(fields, keys) or
             not fields.get("branch") and any(map(task_branch, linked)))
    if match:
      if predates_merge(fields):
        records.append(row["path"])
        tasks.update(linked)
    elif (not fields.get("branch") and
          "scratch" in fields.get("kind", "").split(" + ")):
      scratch.append(row)
  if not sweep:
    for ident, task in held.items():
      if time.monotonic() >= deadline:
        return [], []
      if matches(task, ("title", "links")) or task_branch(ident):
        tasks.add(ident)
  for row in scratch:
    if time.monotonic() >= deadline:
      return [], []
    fields = row["fields"]
    if (tasks.intersection(comma(fields.get("tasks", ""))) and
        predates_merge(fields)):
      records.append(row["path"])
  return sorted(tasks), records


def reminder(pr, path, tasks, records, extra, deadline, *, neutral=False):
  names = ", ".join(tasks[:5] + records[:3])
  if len(records) > 3 or len(tasks) > 5:
    names += ", …"
  heading = f'Merged #{pr["number"]} ({json.dumps(pr["headRefName"][:96])})'
  if neutral:
    return f"{heading} · open records here · {names}"
  lines = [
    f"{heading} · {names}",
    leftovers(path, deadline),
    "Log merge, check merged/cleanup/docs/work-reviewed as verified, "
    "close or record remaining work.",
    "Keep useful evidence in the task evidence folder.",
    "Verify worktrees, branches and scratch individually before cleanup.",
  ]
  if isinstance(extra, list):
    lines.extend(" ".join(line.split())[:160] for line in extra[:2]
                 if isinstance(line, str))
  return "\n".join(line for line in lines if line)
