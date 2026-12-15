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

from agent_records_core import RecordsError, comma, parse_time

WINDOW = 300
LIMIT = 30
FIELDS = "number,url,state,headRefName,mergedAt"
VALUE_FLAGS = ("-A", "--author-email", "-b", "--body", "-F", "--body-file",
               "-t", "--subject", "--match-head-commit", "-R", "--repo")
FLAGS = ("-d", "--delete-branch", "-m", "--merge", "-s", "--squash",
         "-r", "--rebase", "--admin")


def completed(payload, provider):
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
    streams = ("stdout", "stderr", "output")
    result = "\n".join(result.get(k, "") for k in streams)
  elif provider != "codex" or not isinstance(result, str):
    return False
  # Codex unified exec gives hooks raw output even on nonzero exit.
  return not re.search(r"(?im)^[ \t]*(?:GraphQL:|HTTP [45]|fatal:|error[: ]|"
                       r"failed |could not |gh:|usage:|"
                       r"exit (?:code|status) [1-9]|"
                       r"process exited with code [1-9])|"
                       r"already (?:been )?merged|"
                       r"not mergeable|added to the merge queue", result)


def target(command, commands):
  """Return (selector, requested repository) for a single literal invocation."""
  command = command.strip()
  if not command or any(c in command for c in "\n\r;&|()<>$`"):
    return None
  words = shlex.split(command, comments=True)
  if len(words) == 3 and Path(words[0]).name in ("sh", "bash", "zsh", "dash"):
    if words[1] in ("-c", "-lc"):
      words = shlex.split(words[2], comments=True)
  while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
    if words[0].startswith(("GH_REPO=", "GH_HOST=", "GIT_DIR=",
                            "GIT_WORK_TREE=")):
      return None
    words.pop(0)
  if not words or not isinstance(commands, list):
    return None
  words[0] = Path(words[0]).name
  for prefix in commands:
    parts = shlex.split(prefix)
    if parts and words[:len(parts)] == parts:
      break
  else:
    return None
  selector = repo = ""
  args = iter(words[len(parts):])
  for word in args:
    flag, sep, value = word.partition("=")
    if word in FLAGS:
      continue
    if flag in VALUE_FLAGS:
      value = value if sep else next(args, "")
      if not value:
        return None
      if flag in ("-R", "--repo"):
        repo = value
    elif word.startswith("-") or selector or not word:
      return None
    else:
      selector = word
  return selector, repo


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


def lookup(cwd, deadline, repo, request):
  args = ["--repo", "github.com/" + repo, "--json", FIELDS]
  if request is None:
    args = ["list", "--state", "merged", "--limit", str(LIMIT), *args]
  else:
    selector, requested = request
    if requested and requested.lower().removeprefix("github.com/") != repo:
      return []
    if "://" in selector:
      url = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/(\d+)/?",
                         selector, re.I)
      if not url:
        return []
      selector = url[1]
    if not selector:
      selector = run(cwd, deadline, "git", "branch", "--show-current").strip()
    if not selector or selector.startswith("-"):
      return []
    args = ["view", selector, *args]
  try:
    data = json.loads(run(cwd, deadline, "gh", "pr", *args))
  except ValueError:
    return []
  if request is None:
    return data[:LIMIT] if isinstance(data, list) else []
  if not isinstance(data, dict):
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


def timestamp(value):
  try:
    return parse_time(value).timestamp()
  except (RecordsError, TypeError):
    return 0


def eligible(tasks, entries, ids):
  held = {}
  for task in tasks:
    if (task.get("status") in ("in-progress", "in-review", "blocked") and
        timestamp(task.get("expires", "")) > time.time() and
        (task.get("owner") in ids or
         ids.intersection(comma(task.get("helpers", ""))))):
      held[task["id"]] = task
  owned = []
  for row in entries:
    fields = row["fields"]
    linked = held.keys() & set(comma(fields.get("tasks", "")))
    if fields.get("status") == "open" and (fields.get("agent") in ids or linked):
      owned.append(row)
  return held, owned


def mentions(text, value):
  return value and re.search(r"(?<![\w./-])" + re.escape(value) +
                             r"(?![\w./-])", text)


def correlate(pr, path, held, entries, sweep):
  branch = pr["headRefName"]
  stamp = pr["mergedAt"].replace("Z", "+00:00")
  when = datetime.fromisoformat(stamp).timestamp()
  if not sweep and not -30 <= time.time() - when <= WINDOW:
    return [], []
  paths = [path] if path else []
  if path and path.startswith(str(Path.home()) + "/"):
    paths.append("~" + path[len(str(Path.home())):])

  def matches(fields, keys):
    if fields.get("branch"):
      return fields["branch"] == branch
    text = " ".join(fields.get(k, "") for k in keys)
    return any(mentions(text, token) for token in (branch, pr["url"], *paths))

  tasks, records, scratch = set(), [], []
  for row in entries:
    fields = row["fields"]
    if sweep and not 0 < timestamp(fields.get("date")) <= when:
      continue
    keys = ("location", "why", "notes", "cleanup-how", "cleanup-when")
    if matches(fields, keys):
      records.append(row["path"])
      tasks.update(t for t in comma(fields.get("tasks", ""))
                   if re.fullmatch(r"T-\d+", t))
    elif (not fields.get("branch") and
          "scratch" in fields.get("kind", "").split(" + ")):
      scratch.append(row)
  if not sweep:
    for ident, task in held.items():
      if (matches(task, ("title", "links")) or
          re.search(r"(?<!\w)" + re.escape(ident) + r"(?!\w)", branch, re.I)):
        tasks.add(ident)
    if not tasks and not records and len(held) == 1 and not entries:
      tasks.update(held)
  records.extend(row["path"] for row in scratch
                 if tasks.intersection(comma(row["fields"].get("tasks", ""))))
  return sorted(tasks), records


def reminder(pr, path, tasks, records, extra, deadline):
  names = ", ".join(tasks[:5] + records[:3])
  if len(records) > 3 or len(tasks) > 5:
    names += ", …"
  lines = [
    f'Merged #{pr["number"]} ({json.dumps(pr["headRefName"][:96])}) · {names}',
    leftovers(path, deadline),
    "Log merge, check merged/cleanup/docs/work-reviewed as verified, "
    "close or record remaining work.",
    "Keep useful evidence in the task evidence folder.",
    "Verify worktrees, branches and scratch individually before cleanup.",
  ]
  if isinstance(extra, list):
    lines.extend(line for line in extra[:2] if isinstance(line, str))
  return "\n".join(line for line in lines if line)
