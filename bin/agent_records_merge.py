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


# Only unquoted operators split commands. Keep original text for shlex
# and replace substitutions with a nonliteral token, never evaluating them.
TOKEN = re.compile(r"""
  (?P<quoted>'[^']*'|"(?:\\.|[^"\\])*"|\\.|`[^`]*`)
  |(?P<comment>(?<!\S)\#[^\n]*)
  |(?P<sub>\$\()
  |(?P<group>[()])
  |(?P<redirect>(?:(?<!\S)\d+)?(?:[<>]&\d+|>>?|<<-?|<))
  |(?P<op>&&|\|\||[;|&\n])
  |(?P<unclosed>['"`])
""", re.VERBOSE)


def segments(command):
  """Yield a simple command's text and its surrounding control operators."""
  command = command.replace("\\\n", "")
  before = ""
  parts = []
  start = depth = 0
  for match in TOKEN.finditer(command):
    kind, token = match.lastgroup, match[0]
    if kind == "unclosed":
      return
    if depth:
      if token in ("$(", "("):
        depth += 1
      elif token == ")":
        depth -= 1
        start = match.end()
      continue
    if kind == "quoted":
      continue
    parts.append(command[start:match.start()])
    start = match.end()
    if kind == "sub":
      parts.append("$substitution")
      depth = 1
    elif kind == "redirect":
      parts.append(" " if "&" in token else " <> ")
    elif kind in ("op", "group"):
      text = "".join(parts).strip()
      if text:
        yield text, before, token
      if kind == "group":
        yield "", token, token
      if text or kind == "group" or before == ")":
        before = token
      parts.clear()
  if not depth:
    yield "".join(parts) + command[start:], before, ""


def arguments(text):
  words = iter(shlex.split(text))
  # File descriptor duplication has no argument. Ordinary redirections
  # consume a filename even if it resembles a PR number or a flag.
  args = []
  for word in words:
    if word == "<>":
      next(words, None)
    else:
      args.append(word)
  return args


def unwrap(words):
  while words:
    if re.match(r"^[A-Za-z_]\w*=", words[0]):
      if words[0].startswith(("GH_REPO=", "GH_HOST=", "GIT_DIR=",
                              "GIT_WORK_TREE=")):
        return []
      words = words[1:]
    elif (words[0] in ("!", "{") or
          Path(words[0]).name in ("env", "command", "time", "nohup")):
      words = words[1:]
    elif (len(words) >= 2 and Path(words[0]).name == "timeout" and
          re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", words[1])):
      words = words[2:]
    else:
      break
  return words


def literal(word):
  return not any(char in word for char in "$`*?[]\n")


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
        if not literal(value):
          return None
        repo = value.lower().removeprefix("github.com/")
        if not re.fullmatch(r"[\w-]+/[\w.-]+", repo):
          return None
    elif word.startswith("-") or selector or not word or not literal(word):
      # Includes --disable-auto, which does not request a merge.
      return None
    else:
      selector = word
  return Request(selector, repo, auto)


def target(command, commands, cwd=None, depth=0):
  """Find the first literal foreground merge and its effective directory."""
  cwd = cwd or os.getcwd()
  prefixes = [shlex.split(cmd) for cmd in commands if cmd.strip()]
  subshell = 0
  dirs = []
  directory_guard = False
  for text, before, after in segments(command):
    if not text and after == "(":
      directory_guard = False
      subshell += 1
      continue
    if not text and after == ")" and subshell:
      subshell -= 1
      continue
    if subshell:
      # Neither its directory changes nor its exit status are the parent's.
      continue
    args = arguments(text)
    words = unwrap(args)
    # A recent merge confirms PR state, not which branch of a shell program
    # ran. Never carry a speculative directory into a subsequent lookup.
    if (before == "&&" and not directory_guard or
        before == "||" or after in ("||", "(") or
        words and words[0] in ("if", "then", "elif", "else", "case", "while",
                              "until", "for", "select", "do", "function",
                              "exit", "return", "exec")):
      return None
    directory_guard = False
    if not words:
      continue
    if words[0] in ("cd", "pushd", "popd"):
      if before == "|" or after in ("&", "|") or args[0] != words[0]:
        return None
      directory_guard = after == "&&"
      if words[0] == "popd":
        if not dirs or len(words) != 1:
          return None
        cwd = dirs.pop()
        continue
      arg = words[-1]
      if arg.startswith("$HOME/"):
        arg = "~/" + arg[6:]
      if (not literal(arg) or arg == "-" or
          not (len(words) == 2 or len(words) == 3 and words[1] == "--")):
        return None
      if words[0] == "pushd":
        dirs.append(cwd)
      cwd = os.path.abspath(os.path.join(cwd, os.path.expanduser(arg)))
      continue
    if before == "|" or after == "&":
      continue
    words[0] = Path(words[0]).name
    if (depth < 2 and len(words) == 3 and words[1] in ("-c", "-lc")
        and words[0] in ("sh", "bash", "zsh", "dash")):
      nested = target(words[2], commands, cwd, depth + 1)
      if nested:
        return nested
    for prefix in prefixes:
      if prefix and words[:len(prefix)] == prefix:
        request = parse_args(words[len(prefix):])
        if request:
          return request, cwd
  return None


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
  """Pin lookups to this checkout. Never pass a URL from a record to gh."""
  if not shutil.which("gh"):
    return None
  remote = run(cwd, deadline, "git", "remote", "get-url", "origin").strip()
  match = re.fullmatch(r"(?:https://|(?:ssh://)?git@)github\.com[:/]"
                       r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", remote, re.I)
  return match[1].lower() if match else None


def checkout(cwd, requested, deadline):
  """Return an exact checkout or a qualified key and possible redirects.

  A same-name origin is only a candidate until confirmed by GitHub.
  """
  repo = repository(cwd, deadline)
  if not requested or repo == requested:
    return cwd, repo, {}
  name = requested.split("/")[1]
  candidates = {}
  if repo and repo.endswith("/" + name):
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
  """Take the canonical repository from gh's origin-pinned response."""
  if not isinstance(pr, dict) or type(pr.get("number")) is not int:
    return None
  url = PULL_URL.fullmatch(str(pr.get("url")))
  if url and url[2] == str(pr["number"]):
    return url[1].lower()
  return None


def lookup(cwd, deadline, repo, request):
  """Return confirmed rows, distinguishing a failed query from no matches."""
  args = ["--repo", "github.com/" + repo, "--json", FIELDS]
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
    if not selector:
      selector = run(cwd, deadline, "git", "branch", "--show-current").strip()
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
  """Select the records and checkout for one origin-pinned PR lookup."""
  url = PULL_URL.fullmatch(request.selector)
  requested = request.repo or (url[1].lower() if url else "")
  path, repo, alternatives = checkout(cwd, requested, deadline)
  if not repo or not os.path.isdir(path or cwd):
    return None

  def records(path):
    scope = ["--here"] if path else []
    if requested:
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

  pulls = None
  if not path and request.selector:
    held, owned = records(None)
    if held or owned:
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
