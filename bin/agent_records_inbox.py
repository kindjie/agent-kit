"""Unread task messages: lines addressed to an agent it has not yet seen.

Each agent has a read cursor per task, kept on this machine under
${XDG_STATE_HOME:-~/.local/state}/agent-kit/inbox/, never in the records
repository. A cursor advances only when the lines after it were shown to
that agent: by a write that printed them, `agent-task unread`, a `show`
that printed them, or `watch --for` the caller's own ID. A `show` or
`watch` given --after counts everything before that cursor as consumed.
Without a cursor, reading starts after the agent's own last entry on the
task.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import sys

from agent_records_core import (ID_RE, RecordsError, atomic, comma,
                                current_id, state_path)
from agent_records_tasks import (CLOSED, addressed, cursor, log_lines,
                                 read_task, task_files, task_path)

SHOW_LIMIT = 8
CURSOR_RE = re.compile(r"\d+:[0-9a-f]{16}\Z")
HEADER = "Unread messages addressed to you"


def author(line):
  """The actor of a log line: '- DATE TIME ZONE actor ...'."""
  parts = line.split(" ", 5)
  return parts[4] if len(parts) > 4 else ""


def caller(explicit=None):
  """The ID this reader would write as, or None; never raises or prints.

  Like writes: --agent, else AGENT_ID, else the session-derived ID.
  """
  explicit = explicit or os.environ.get("AGENT_ID")
  if explicit:
    return explicit if ID_RE.fullmatch(explicit) else None
  try:
    with contextlib.redirect_stderr(io.StringIO()):
      ident = current_id()[0]
  except RecordsError:
    return None
  return ident if ident and ID_RE.fullmatch(ident) else None


def _path(agent):
  return state_path("inbox") / (agent + ".json")


def _load(agent):
  try:
    data = json.loads(_path(agent).read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return {}
  return data if isinstance(data, dict) else {}


def stored(agent, root, task, data=None):
  data = _load(agent) if data is None else data
  queue = data.get(str(root.resolve()))
  value = queue.get(task) if isinstance(queue, dict) else None
  return value if isinstance(value, str) and CURSOR_RE.match(value) else None


def start(lines, agent, saved):
  """Index of the first unread line."""
  if saved:
    count = int(saved.split(":", 1)[0])
    if count <= len(lines) and cursor(lines[:count]) == saved:
      return count
  for index in range(len(lines) - 1, -1, -1):
    if author(lines[index]) == agent:
      return index + 1
  return 0


def unread_lines(lines, agent, begin):
  return [line for line in lines[begin:]
          if author(line) != agent and addressed(line, agent)]


def save(agent, root, task, value):
  """Advance agent's cursor for task; a lower count never replaces."""
  directory = state_path("inbox")
  directory.mkdir(parents=True, exist_ok=True, mode=0o700)
  fd = os.open(directory / (agent + ".lock"),
               os.O_RDWR | os.O_CREAT, 0o600)
  try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    data = _load(agent)
    key = str(root.resolve())
    queue = data.get(key)
    if not isinstance(queue, dict):
      queue = {}
    old = queue.get(task)
    if (isinstance(old, str) and CURSOR_RE.match(old) and
        int(old.split(":", 1)[0]) > int(value.split(":", 1)[0])):
      return
    queue[task] = value
    data[key] = queue
    atomic(_path(agent), json.dumps(data, sort_keys=True).encode(),
           mode=0o600)
  finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def mark_read(agent, root, task, lines, shown_from):
  """Advance when everything after the cursor was shown; never raises."""
  if not agent:
    return
  try:
    saved = stored(agent, root, task)
    current = cursor(lines)
    if saved != current and shown_from <= start(lines, agent, saved):
      save(agent, root, task, current)
  except Exception:  # a read cursor must never fail the command
    pass


def block(task, lines, header=True):
  shown = lines[-SHOW_LIMIT:]
  out = [HEADER + " on " + task + " (act on these first):"] if header else []
  if len(lines) > len(shown):
    out.append(f"({len(lines) - len(shown)} earlier; agent-task show "
               f"{task} --full prints them)")
  # One task's block needs no task prefix; a listing across tasks does.
  prefix = "" if header else task + " "
  out.extend(prefix + line for line in shown)
  return out


def before_write(root, task, agent):
  """Unread lines for agent, read under the write lock before it writes."""
  try:
    _, _, body = read_task(task_path(root, task))
    lines = log_lines(body)
    return unread_lines(lines, agent,
                        start(lines, agent, stored(agent, root, task)))
  except Exception:
    return None


def after_write(root, task, agent, pending):
  """Print what before_write found, then advance; never raises."""
  if pending is None:
    return
  try:
    _, _, body = read_task(task_path(root, task))
    lines = log_lines(body)
    if pending:
      print("\n".join(block(task, pending)))
    save(agent, root, task, cursor(lines))
  except Exception:
    pass


def held(fields, agent):
  return fields.get("status") not in CLOSED and (
    fields.get("owner") == agent or
    agent in comma(fields.get("helpers", "")))


def unread(root, args, authoritative):
  agent = caller(args.agent)
  if not agent:
    raise RecordsError("unread needs --agent ID or AGENT_ID", 2)
  found = []
  data = _load(agent)
  for path in task_files(root):
    fields, _, body = read_task(path)
    if not held(fields, agent):
      continue
    task = fields["id"]
    lines = log_lines(body)
    pending = unread_lines(
      lines, agent, start(lines, agent, stored(agent, root, task, data)))
    if pending:
      found.append((task, pending, cursor(lines)))
  if args.json:
    print(json.dumps({"agent": agent, "authoritative": authoritative,
                      "messages": [{"task": task,
                                    "lines": lines[-SHOW_LIMIT:],
                                    "omitted": max(0, len(lines) -
                                                   SHOW_LIMIT),
                                    "cursor": value}
                                   for task, lines, value in found]}))
  elif found:
    prefix = "" if authoritative else "UNVERIFIED "
    print(prefix + HEADER + " (act on these first):")
    for task, lines, _ in found:
      for line in block(task, lines, header=False):
        print(prefix + line)
  if authoritative and not args.peek:
    try:
      for task, _, value in found:
        save(agent, root, task, value)
    except OSError as exc:
      print("agent-task: read cursor not saved: " + str(exc),
            file=sys.stderr)
