"""Task records and command implementation."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import timedelta
from pathlib import Path

from agent_records_core import (
  DirtyPath, EXIT_TEXT, FORCE_TEXT, RecordsError, comma, config, directory,
  doctor,
  duration, file_bytes, git, init_repo, joined, locks, machine, mutate,
  mutate_cross, now, one_line, parse_document, parse_time, pending_seconds,
  record_locks,
  render_document, repo_key, require_agent, slug, stamp, sync,
  is_record, lint_layout,
)


ORDER = ("id", "title", "status", "owner", "expires", "helpers", "priority",
         "severity", "repos", "produces-changes", "created", "links",
         "related", "depends-on", "estimates", "storypoints",
         "execution-model", "estimate-model-unknown", "helper-models", "review",
         "blocked-on-owner", "closed")
OPTIONAL = ("depends-on", "estimates", "storypoints", "execution-model",
            "estimate-model-unknown", "helper-models")
STORYPOINTS = ("1", "2", "3", "5", "8", "13", "20")
FIXED = (
  ("merged", "merged on the default branch, its CI green"),
  ("cleanup", "worktrees, branches, stashes and scratch removed"),
  ("docs", "documentation updated"),
  ("work-reviewed", "the work was reviewed"),
)
LIVE = ("open", "in-progress", "in-review", "blocked")
CLOSED = ("done", "cancelled", "abandoned", "superseded")
# Local history searched for a cursor that a replay moved.
REPLAY_SCAN = 2000
REPLAY_LIMIT = 100


def dependency_ids(value):
  if not value:
    return []
  ids = [part.strip() for part in value.split(",")]
  if (any(not re.fullmatch(r"T-[0-9]{4,}", ident) for ident in ids) or
      len(ids) != len(set(ids))):
    raise RecordsError("invalid or duplicate dependency task ID", 1)
  return ids


def prerequisite_id(value):
  if not re.fullmatch(r"T-[0-9]{4,}", value):
    raise RecordsError("invalid prerequisite task ID", 2)
  return value


def model_id(value):
  if not isinstance(value, str) or not re.fullmatch(
      r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,199}", value):
    raise RecordsError("invalid model ID", 2)
  return value


def validate_estimates(estimates):
  if not isinstance(estimates, dict):
    raise RecordsError("estimates must be a model-to-metrics object", 2)
  for model, metrics in estimates.items():
    model_id(model)
    if (not isinstance(metrics, dict) or not metrics or
        set(metrics) - {"wall-seconds", "tokens", "wall-seconds-unknown",
                        "tokens-unknown"}):
      raise RecordsError("invalid estimate metrics", 2)
    for key, value in metrics.items():
      if key.endswith("-unknown"):
        unknown_reason(value)
        if key[:-8] in metrics:
          raise RecordsError("estimate has both value and unknown reason", 2)
        continue
      elif key == "tokens":
        valid = type(value) is int and value >= 0
      else:
        valid = (type(value) in (int, float) and value >= 0 and
                 (type(value) is int or math.isfinite(value)))
      if not valid:
        raise RecordsError("invalid estimated " + key, 2)
  return estimates


def unknown_reason(value):
  if not isinstance(value, str) or not value.strip():
    raise RecordsError("unknown estimate requires a nonblank reason", 2)
  return one_line(value, "unknown estimate reason")


def estimate_metrics(args):
  metrics = {}
  for key, attr in (("wall-seconds", "wall_seconds"), ("tokens", "tokens")):
    value = getattr(args, attr, None)
    reason = getattr(args, "wall_unknown" if key == "wall-seconds"
                     else "tokens_unknown", None)
    if value is not None and reason is not None:
      raise RecordsError("choose estimate value or unknown reason", 2)
    if value is not None:
      metrics[key] = value
    elif reason is not None:
      metrics[key + "-unknown"] = unknown_reason(reason)
  return metrics


def apply_start_estimates(fields, args, reuse=False):
  metrics = estimate_metrics(args)
  if metrics:
    model = getattr(args, "model", None) or (
      fields.get("execution-model") if reuse else None)
    if not model or getattr(args, "model_unknown", None) is not None:
      raise RecordsError("inline estimates require a known execution model", 2)
    estimates = read_estimates(fields.get("estimates", ""))
    prior = estimates.setdefault(model_id(model), {})
    for key, value in metrics.items():
      prior.pop(key[:-8] if key.endswith("-unknown") else key + "-unknown",
                None)
      prior[key] = value
    validate_estimates(estimates)
    fields["estimates"] = json.dumps(estimates, sort_keys=True, allow_nan=False)
  execution_estimates(fields, args, reuse=reuse)


def claim_hours(value):
  hours = duration(value if value is not None else "2", "hours")
  if hours > 24:
    raise RecordsError("claim is limited to 24 hours", 2)
  return hours


def execution_estimates(fields, args=None, reuse=False):
  """Select the execution model, then apply the local estimate policy."""
  selected = getattr(args, "model", None)
  unknown = getattr(args, "model_unknown", None)
  model = model_id(selected) if selected is not None else (
    fields.get("execution-model", "") if reuse else "")
  reason = unknown_reason(unknown) if unknown is not None else (
    fields.get("estimate-model-unknown", "") if reuse else "")
  if selected is not None:
    reason = ""
  if unknown is not None:
    model = ""
  if model and reason:
    raise RecordsError("execution model also marked unknown", 2)
  if model:
    fields["execution-model"] = model_id(model)
  else:
    fields.pop("execution-model", None)
  if reason:
    fields["estimate-model-unknown"] = unknown_reason(reason)
  else:
    fields.pop("estimate-model-unknown", None)
  policy = config().get("estimate_policy", "off")
  if policy == "off":
    return
  missing = []
  if not model and not reason:
    missing.append("execution model (--model ID or --model-unknown REASON)")
  elif model:
    metrics = read_estimates(fields.get("estimates", "")).get(model, {})
    missing = [key for key in ("wall-seconds", "tokens")
               if key not in metrics and key + "-unknown" not in metrics]
  if missing:
    message = "missing execution estimates: " + ", ".join(missing)
    if args is not None:
      task = fields["id"] if args.command == "new" else args.task
      selection = "claim " + task
      if args.command == "helper":
        selection = "helper add " + args.task + " " + args.helper_id
      elif args.command == "handoff":
        selection = ("handoff " + args.task + " --to " + args.to +
                     " --note REASON")
      message += (". Record resources with agent-task --agent <id> estimate "
                  "set " + task + " MODEL --wall-seconds N --tokens N "
                  "(or --wall-unknown/--tokens-unknown REASON); select with "
                  "agent-task --agent <id> " + selection +
                  " --model MODEL (or --model-unknown REASON)")
      if args.command == "new" and policy == "require":
        message = ("missing execution estimates: " + ", ".join(missing) +
                   ". Retry new --claim with --model MODEL and "
                   "--wall-seconds N --tokens N (or unknown reasons), "
                   "or --model-unknown REASON; no task was created")
      candidates = read_estimates(fields.get("estimates", ""))
      if candidates:
        message += ". Recorded model IDs: " + ", ".join(sorted(candidates))
    if policy == "require":
      raise RecordsError(message, 1)
    print("warning: " + message, file=sys.stderr)


def read_object(value, label):
  def unique_object(pairs):
    result = {}
    for key, item in pairs:
      if key in result:
        raise RecordsError("duplicate " + ("estimate" if label == "estimates"
                                           else label) + " key: " + key, 2)
      result[key] = item
    return result
  try:
    result = json.loads(value or "{}", object_pairs_hook=unique_object)
  except (ValueError, TypeError):
    raise RecordsError("invalid " + label + " JSON", 2)
  if not isinstance(result, dict):
    message = ("estimates must be a model-to-metrics object"
               if label == "estimates" else label + " must be an object")
    raise RecordsError(message, 2)
  return result


def read_estimates(value):
  return validate_estimates(read_object(value, "estimates"))


def read_helper_models(value):
  result = read_object(value, "helper-models")
  for agent, selection in result.items():
    if not re.fullmatch(r"[A-Za-z0-9._@:-]{1,64}", agent):
      raise RecordsError("invalid helper model agent ID", 2)
    if not isinstance(selection, dict):
      raise RecordsError("invalid helper model selection", 2)
    if set(selection) == {"model"}:
      model_id(selection["model"])
    elif set(selection) == {"unknown"}:
      unknown_reason(selection["unknown"])
    else:
      raise RecordsError("helper needs model or unknown reason", 2)
  return result


def dependency_inventory(root):
  records, duplicates = {}, set()
  verified = True
  for path in task_files(root, True):
    try:
      fields, _, _ = read_task(path)
      ident = fields["id"]
      if ident in records or ident in duplicates:
        duplicates.add(ident)
        records.pop(ident, None)
        raise RecordsError("duplicate task ID: " + ident, 1)
      records[ident] = fields
    except RecordsError as exc:
      verified = False
      print("Warning: " + str(exc), file=sys.stderr)
  return records, verified


def dependency_view(root, args, authoritative=True):
  fields, _, _ = read_task(task_path(root, args.task))
  records, verified = dependency_inventory(root)
  authoritative = authoritative and verified
  prerequisites = [read_task(task_path(root, ident))[0]
                   for ident in dependency_ids(fields.get("depends-on", ""))]
  dependents = []
  for other in records.values():
    try:
      if args.task in dependency_ids(other.get("depends-on", "")):
        dependents.append(other)
    except RecordsError as exc:
      authoritative = False
      print("Warning: " + other["id"] + ": " + str(exc), file=sys.stderr)
  dependents.sort(key=lambda row: row["id"])
  if args.json:
    print(json.dumps({"task": fields, "prerequisites": prerequisites,
                      "dependents": dependents,
                      "authoritative": authoritative}))
    return
  prefix = "" if authoritative else "UNVERIFIED "
  print(prefix + fields["id"] + " " + fields["status"] + " " + fields["title"])
  for heading, rows in (("Prerequisites", prerequisites),
                        ("Dependents", dependents)):
    print(prefix + heading + ":")
    if not rows:
      print(prefix + "  none")
    for row in rows:
      print(prefix + "  " + row["id"] + " " + row["status"] + " " +
            row["title"])


def dependencies_done(records, fields):
  try:
    for ident in dependency_ids(fields.get("depends-on", "")):
      if ident not in records:
        raise RecordsError("missing or unreadable dependency " + ident, 1)
      if records[ident].get("status") != "done":
        return False
    return True
  except RecordsError as exc:
    print("Warning: " + fields["id"] + ": " + str(exc), file=sys.stderr)
    return False


def task_available(records, fields):
  """The shared advisory readiness rule used by next and the live view."""
  return (fields.get("status") in LIVE and not live_owner(fields) and
          fields["status"] != "blocked" and
          fields.get("review", "").split(" ")[0] not in
          ("required", "pending", "failed") and
          dependencies_done(records, fields))


def task_files(root, archived=False):
  paths = [p for p in root.glob("T-*-*.md") if is_record(p.name, "tasks")]
  if archived:
    paths += [p for p in (root / "archive").glob("T-*-*.md")
              if is_record(p.name, "tasks")]
  return sorted(paths)


def task_paths_in(root, tree):
  """Task files of a commit's tree, by path relative to root."""
  return {name: root / name for name in tree.entries
          if is_record(name, "tasks")}


def task_path(root, ident, archived=True):
  return find_task(task_files(root, archived), ident)


def find_task(paths, ident):
  if not re.fullmatch(r"T-\d{4,}", ident):
    raise RecordsError("invalid task ID", 2)
  matches = [p for p in paths if p.name.startswith(ident + "-")]
  if len(matches) != 1:
    raise RecordsError("task not found or duplicate: " + ident, 1)
  return matches[0]


def read_task(path, raw=None):
  fields, order, body = parse_document(
    path.read_bytes() if raw is None else raw)
  filename_id = "-".join(path.name.split("-")[:2])
  if fields.get("id") != filename_id:
    raise RecordsError("task ID and filename disagree: " + str(path), 2)
  return fields, order, body


def put_task(fields, order, body):
  keys = list(ORDER) + [key for key in order if key not in ORDER]
  return render_document(fields, keys, body)


def split_task_log(body):
  match = re.search(r"(?m)^## Log\s*$", body)
  if not match:
    raise RecordsError("task has no Log section", 2)
  # Records end lines with \n only; splitlines() would also split on
  # U+2028 and similar inside a line, letting text forge another entry.
  lines = [line.removesuffix("\r") for line in body[match.end():].split("\n")
           if line.startswith("- ")]
  return body[:match.start()], lines


def log_lines(body):
  return split_task_log(body)[1]


def append_log(body, actor, text, to=None):
  one_line(text, "log text")
  if not text:
    raise RecordsError("log text must not be empty", 2)
  line = "- " + stamp() + " " + actor
  if to:
    recipients = list(dict.fromkeys(to))
    if not all(re.fullmatch(r"[A-Za-z0-9._@:-]{1,64}", value)
               for value in recipients):
      raise RecordsError("invalid message recipient", 2)
    line += " -> " + ",".join(recipients)
  line += " -- " + text
  return body + ("" if body.endswith("\n") else "\n") + line + "\n"


def cursor(lines):
  raw = "\n".join(lines).encode()
  return str(len(lines)) + ":" + hashlib.sha256(raw).hexdigest()[:16]


def unread_positions(root, task, lines, after):
  """Indexes of the lines a cursor has not consumed; None if it is stale.

  Local commits are readable before they are published, and publishing can
  replay them after lines another machine wrote earlier. A cursor taken
  before such a replay still counts its own lines, so match those in order
  and return the rest. An edited or removed line stays a stale cursor.
  """
  count = int(after.split(":", 1)[0])
  if count <= len(lines) and cursor(lines[:count]) == after:
    return list(range(count, len(lines)))
  for earlier in replayed_logs(root, task):
    if len(earlier) >= count and cursor(earlier[:count]) == after:
      fresh, index = [], 0
      for position, line in enumerate(lines):
        if index < count and line == earlier[index]:
          index += 1
        else:
          fresh.append(position)
      return fresh if index == count else None
  return None


def replayed_logs(root, task):
  """Yield the task's log as it was just before each recent replay."""
  from agent_records_publish import INSTALL
  output = git(root, "log", "--no-show-signature", "--walk-reflogs",
               "--format=%H%x09%gs",
               "--max-count=" + str(REPLAY_SCAN), "HEAD", check=False)[1]
  entries = [line.split("\t", 1) for line in output.splitlines()]
  names = {path.name for path in task_files(root, True)
           if path.name.startswith(task + "-")}
  before = [older[0] for newer, older in zip(entries, entries[1:])
            if newer[1] == INSTALL]
  for commit in before[:REPLAY_LIMIT]:
    for path in (path for name in names for path in (name, "archive/" + name)):
      code, text, _ = git(root, "show", commit + ":" + path, check=False)
      if code == 0:
        yield log_lines(text.partition("\n\n")[2])
        break


def addressed(line, ident):
  prefix = line.split(" -- ", 1)[0]
  if " -> " not in prefix:
    return False
  recipients = prefix.rsplit(" -> ", 1)[1].split(",")
  return ident in recipients or "all" in recipients


def live_owner(fields):
  owner = fields.get("owner", "none")
  expiry = fields.get("expires", "")
  if owner == "none" or not expiry:
    return None
  return owner if parse_time(expiry) > now() else None


def heartbeat(fields, agent):
  if live_owner(fields) != agent:
    return
  current = parse_time(fields["expires"])
  fields["expires"] = stamp(max(current, now() + timedelta(hours=2)))


def permission(fields, agent, operation, force=None, helper=False,
               unowned=False):
  owner = live_owner(fields)
  if owner == agent:
    return False
  if helper and owner and agent in comma(fields.get("helpers", "")):
    return False
  if unowned and owner is None:
    return False
  if owner:
    if force:
      return True
    raise RecordsError("task claimed by " + owner + "; --force requires "
                       "owner instruction", 1)
  if force:
    raise RecordsError("claim task before " + operation +
                       "; --force cannot create a claim", 1)
  task = fields.get("id", "TASK")
  lapsed = (" (your claim expired " + fields["expires"] + ")"
            if fields.get("owner") == agent and fields.get("expires") else "")
  raise RecordsError("claim task before " + operation + lapsed + "; run "
                     "agent-task --agent " + agent + " claim " + task, 1)


def forced(body, agent, reason):
  return append_log(body, agent, "FORCED by " + agent + ": " + reason)


def default_repos(extra):
  current = repo_key()
  return joined(([current] if current else []) + list(extra or []))


def new_task(root, args, agent, push, changes=None):
  title = one_line(args.title, "title")
  if not args.claim and (args.model is not None or
                         args.model_unknown is not None or
                         args.hours is not None or estimate_metrics(args)):
    raise RecordsError("startup options require new --claim", 2)
  if args.review and (not args.from_design or not re.fullmatch(
      r"passed .+", args.review)):
    raise RecordsError("--review requires --from-design and passed REF", 2)
  highest = max([int(p.name.split("-")[1])
                 for p in task_files(root, True)] or [0])
  try:
    counter = int((root / ".next-id").read_text().strip())
  except (OSError, ValueError):
    raise RecordsError("invalid .next-id", 2)
  number = max(counter, highest + 1, args.remote_counter)
  ident = "T-" + str(number).zfill(4)
  for prerequisite in args.depends_on or []:
    prerequisite_id(prerequisite)
    if prerequisite == ident:
      raise RecordsError("task cannot depend on itself", 1)
    task_path(root, prerequisite)
  relative = ident + "-" + slug(title) + ".md"
  if (root / relative).exists():
    raise RecordsError("task path already exists", 1)
  fields = dict.fromkeys(ORDER, "")
  fields.pop("execution-model")
  fields.pop("estimate-model-unknown")
  fields.pop("helper-models")
  fields.update({"id": ident, "title": title, "status": "open",
                 "owner": "none", "priority": args.priority or "unset",
                 "severity": args.severity or "unset",
                 "repos": default_repos(args.repo),
                 "produces-changes": "no" if args.no_changes else "yes",
                 "created": stamp() + " by " + agent,
                 "review": one_line(args.review, "review") if args.review else
                 ("required" if args.from_design else "n/a"),
                 "blocked-on-owner": "no"})
  fields["depends-on"] = joined(args.depends_on or [])
  fields["estimates"] = "{}"
  fields["storypoints"] = (str(args.storypoints)
                           if args.storypoints is not None else "")
  checklist = "\n".join("- [ ] " + key + ": " + text
                        for key, text in FIXED)
  for check in args.check or []:
    checklist += "\n- [ ] " + one_line(check, "check")
  known = args.known or ""
  plan = args.plan or ""
  if known == "-":
    known = sys.stdin.read()
  else:
    one_line(known, "known")
  if plan == "-":
    plan = sys.stdin.read()
  else:
    one_line(plan, "plan")
  for value in (known, plan):
    if any(line.startswith("## ") for line in value.splitlines()):
      raise RecordsError("section text cannot contain headings", 2)
  body = ("## Known\n\n" + known + "\n\n## Plan\n\n" + plan +
          "\n\n## Done when\n\n" + checklist +
          "\n\n## Log\n")
  if args.from_design:
    fields["links"] = "doc:" + one_line(args.from_design)
  if args.claim:
    hours = claim_hours(args.hours)
    apply_start_estimates(fields, args)
    fields.update(owner=agent, status="in-progress",
                  expires=stamp(now() + timedelta(hours=hours)))
  body = append_log(body, agent, "Created and claimed task" if args.claim
                    else "Created task")
  edits = {relative: put_task(fields, ORDER, body),
           ".next-id": (str(number + 1) + "\n").encode()}
  validate_task_post(root, edits, set(edits))
  published = mutate(root, edits, "Create " + ident, agent, push,
                     other=changes)
  if not published:
    print("Push disabled. " + ident + " is local and may change on sync.",
          file=sys.stderr)
  print(published or ident)


def associations(root, ident, overrides=None):
  if root is None:
    raise RecordsError("changelog directory is not configured", 2)
  found = []
  for path in sorted((root / "entries").glob("*.md")) + sorted(
      (root / "mistakes").glob("*.md")):
    raw = (overrides or {}).get(str(path.relative_to(root)))
    raw = path.read_bytes() if raw is None else raw
    # Readers hold shared locks here, so parse only possible matches.
    if ident.encode() not in raw:
      continue
    fields, _, _ = parse_document(raw)
    if ident in comma(fields.get("tasks", "")):
      found.append((path, fields))
  return found


def checklist(body):
  match = re.search(r"(?s)## Done when\n(.*?)\n## Log", body)
  if not match:
    raise RecordsError("missing completion checklist", 2)
  return match, [line for line in match.group(1).split("\n")
                 if line.startswith("- [")]


def check_texts(line):
  """Possible item texts before a checked line's suffix marker."""
  content = line[6:]
  if line.startswith("- [x] "):
    ends = sorted({match.start() for marker in
                   (" -- evidence: ", ": n/a -- ") for match in
                   re.finditer(re.escape(marker), content)})
    if ends:
      return [content[:end] for end in ends]
  return [content]


def checklist_item(body, item):
  """(index, line, fixed (key, label) or None, key) of a checklist item."""
  _, lines = checklist(body)
  texts = [check_texts(line) for line in lines]
  if re.fullmatch(r"[0-9]+", item):
    index = int(item) - 1
  else:
    matches = [i for i, candidates in enumerate(texts)
               if item in candidates]
    if not matches:
      matches = [i for i, candidates in enumerate(texts)
                 if candidates[-1].startswith(item + ":")]
    if len(matches) > 1:
      numbers = ", ".join(str(i + 1) for i in matches)
      raise RecordsError("ambiguous checklist item; matches " + numbers, 1)
    index = matches[0] if matches else -1
  if not 0 <= index < len(lines):
    raise RecordsError("checklist item not found", 1)
  line = lines[index]
  content = line[6:]
  fixed = (FIXED[index] if index < len(FIXED) and
           content.startswith(FIXED[index][0] + ":") else None)
  if fixed:
    key = fixed[0]
  elif not re.fullmatch(r"[0-9]+", item) and item == texts[index][-1]:
    key = item
  elif len(texts[index]) > 1:
    raise RecordsError("ambiguous stored checklist suffix; select by full "
                       "item text", 1)
  else:
    key = texts[index][0]
  return index, line, fixed, key


def replace_check(body, index, replacement):
  """Replace, or with None remove, the index-th checklist line, leaving
  other sections alone."""
  match, _ = checklist(body)
  lines = match.group(1).split("\n")
  position = [i for i, line in enumerate(lines)
              if line.startswith("- [")][index]
  if replacement is None:
    del lines[position]
  else:
    lines[position] = replacement
  return body[:match.start(1)] + "\n".join(lines) + body[match.end(1):]


def close_ready(fields, body, changes, ident, state, agent="AGENT"):
  """Return the open associated records, refusing with every problem that
  blocks a close in this state."""
  open_records, problems = close_problems(fields, body, changes, ident,
                                          state, agent)
  if problems:
    raise RecordsError(close_refusal(ident, state, problems), 1)
  return open_records


def close_refusal(ident, state, problems):
  return ("cannot close " + ident + " as " + state + ":\n" +
          "\n".join("- " + problem for problem in problems))


def close_problems(fields, body, changes, ident, state, agent,
                   overrides=None):
  """Return (open records, problems): every reason a done close would be
  refused, each with the command that clears it, so one refusal lists
  them all."""
  problems = []
  task = ident
  if state == "done":
    _, lines = checklist(body)
    if len(lines) < 4:
      problems.append("fixed checklist is incomplete; restore the Done "
                      "when items in the task file")
      lines = []
    missing = [key for index, (key, _) in enumerate(FIXED)
               if lines and not lines[index].startswith("- [x] " + key + ":")]
    missing += [repr(line[6:]) for line in lines[len(FIXED):]
                if not line.startswith("- [x] ")]
    if missing:
      problems.append(
        "checklist items not done: " + ", ".join(missing) + "; run "
        "agent-task --agent " + agent + " check " + task + " ITEM "
        "--evidence TEXT (or --na REASON) for each")
    unsupported = [line[6:].split(":", 1)[0] for line in lines
                   if line.startswith("- [x] ") and not (
                     " -- evidence: " in line or ": n/a -- " in line)]
    if unsupported:
      problems.append("checked items lack evidence or an n/a reason: " +
                      ", ".join(unsupported) + "; re-run check with "
                      "--evidence or --na")
    if fields.get("produces-changes") == "yes" and lines:
      waived = [FIXED[index][0] for index in (0, 3)
                if ": n/a -- " in lines[index]]
      if waived:
        problems.append(
          " and ".join(waived) + " need evidence, not n/a, because the "
          "task produces changes; re-run check with --evidence, or run "
          "agent-task --agent " + agent + " set " + task + " "
          "--produces-changes no --reason TEXT if it does not")
    if fields.get("review") not in ("n/a",) and not fields.get(
        "review", "").startswith("passed "):
      problems.append("review is " + (fields.get("review") or "unset") +
                      ", not passed; run agent-task --agent " + agent +
                      " set " + task + " --review 'passed REF'")
    if fields.get("blocked-on-owner") != "no":
      problems.append("task is blocked on owner; run agent-task --agent " +
                      agent + " set " + task + " --blocked-on-owner no once "
                      "the owner has answered")
  open_records = [(p, f) for p, f in associations(changes, ident, overrides)
                  if f.get("status") not in ("closed", "mitigated", "resolved")]
  return open_records, problems


class TaskPlan:
  """Proposed records under the ordered locks, including earlier operations."""

  def __init__(self, root, changes):
    self.root = root
    self.changes = changes
    self.tasks = {}
    self.entries = {}
    self.lines = {}
    self.paths = {str(p.relative_to(root)): p for p in task_files(root, True)}

  def load(self, ident, archived=True):
    paths = (p for p in self.paths.values()
             if archived or p.parent == self.root)
    path = find_task(paths, ident)
    raw = self.tasks.get(str(path.relative_to(self.root)))
    return path, read_task(path, raw)

  def apply(self, args, agent, line=None):
    if args.command == "close":
      operation, edits = close_task(self, args, agent)
    else:
      operation, edits = alter_task(self, args, agent)
    if line is not None:
      for key in edits:
        self.lines.setdefault(key, line)
      if args.command == "close":
        for key in self.entries:
          self.lines.setdefault(key, line)
    for relative, data in edits.items():
      if data is None:
        self.paths.pop(relative, None)
      else:
        self.paths[relative] = self.root / relative
    # No Git changes between lines. Check tracked layout once per plan.
    first = not self.tasks
    self.tasks.update(edits)
    validate_task_post(self.root, self.tasks, set(edits), self.paths,
                       check_layout=first)
    return operation

  def commit(self, operation, agent, push):
    try:
      mutate_cross(self.root, self.changes, self.tasks, self.entries,
                   operation, agent, push)
    except DirtyPath as exc:
      if exc.relative not in self.lines:
        raise
      line = self.lines[exc.relative]
      raise RecordsError(f"batch line {line}: {exc}", exc.code) from exc


def alter_task(plan, args, agent):
  root = plan.root
  path, (fields, order, body) = plan.load(args.task)
  original = dict(fields)
  command = args.command
  force = getattr(args, "force", None)
  forced_action = False
  if command != "reopen" and fields["status"] in CLOSED:
    raise RecordsError("task is closed; reopen first", 1)
  if command == "claim":
    owner = live_owner(fields)
    if owner and owner != agent:
      forced_action = permission(fields, agent, command, force)
    old = fields.get("owner", "none")
    old_expiry = fields.get("expires", "")
    same_owner = old == agent
    hours = claim_hours(args.hours)
    apply_start_estimates(fields, args, reuse=same_owner)
    fields["owner"] = agent
    fields["expires"] = stamp(max(
      parse_time(old_expiry) if owner == agent else now(),
      now() + timedelta(hours=hours)))
    if not same_owner:
      fields["helpers"] = ""
      fields.pop("helper-models", None)
    if fields["status"] in ("open", "blocked") and owner is None:
      fields["status"] = "in-progress"
    takeover = old not in ("none", agent) and (owner is None or forced_action)
    body = append_log(body, agent, "Claimed task" +
                      (" from " + old + " (expiry " + old_expiry + ")"
                       if takeover else "") +
                      ("; execution model " + fields["execution-model"]
                       if fields.get("execution-model") else "") +
                      ("; model unknown: " + fields["estimate-model-unknown"]
                       if fields.get("estimate-model-unknown") else ""))
  elif command == "release":
    forced_action = permission(fields, agent, command, force)
    fields["status"] = args.status or "open"
    fields["owner"] = "none"
    fields["expires"] = ""
    fields["helpers"] = ""
    fields.pop("execution-model", None)
    fields.pop("estimate-model-unknown", None)
    fields.pop("helper-models", None)
    body = append_log(body, agent, "Released task: " + one_line(args.note))
  elif command == "handoff":
    if fields["owner"] == "none":
      raise RecordsError("claim before handoff", 1)
    if not re.fullmatch(r"[A-Za-z0-9._@:-]{1,64}", args.to):
      raise RecordsError("invalid handoff agent ID", 2)
    if live_owner(fields):
      forced_action = permission(fields, agent, command, force)
    old = fields["owner"]
    execution_estimates(fields, args)
    fields["owner"] = one_line(args.to)
    fields["expires"] = stamp(now() + timedelta(hours=2))
    fields["helpers"] = ""
    fields.pop("helper-models", None)
    body = append_log(body, agent, "Handed off from " + old + " to " +
                      args.to + ": " + one_line(args.note))
  elif command == "helper":
    if not re.fullmatch(r"[A-Za-z0-9._@:-]{1,64}", args.helper_id):
      raise RecordsError("invalid helper ID", 2)
    forced_action = permission(fields, agent, command, force)
    helpers = comma(fields.get("helpers", ""))
    models = read_helper_models(fields.get("helper-models", ""))
    if args.action == "add":
      old = models.get(args.helper_id, {})
      selection = {"estimates": fields.get("estimates", ""),
                   "execution-model": old.get("model", ""),
                   "estimate-model-unknown": old.get("unknown", "")}
      execution_estimates(selection, args, reuse=args.helper_id in helpers)
      if selection.get("execution-model"):
        models[args.helper_id] = {"model": selection["execution-model"]}
      elif selection.get("estimate-model-unknown"):
        models[args.helper_id] = {"unknown":
                                 selection["estimate-model-unknown"]}
      helpers.append(args.helper_id)
    else:
      if args.model is not None or args.model_unknown is not None:
        raise RecordsError("helper remove does not accept model selection", 2)
      helpers = [x for x in helpers if x != args.helper_id]
      models.pop(args.helper_id, None)
    fields["helpers"] = joined(helpers)
    if models:
      fields["helper-models"] = json.dumps(models, sort_keys=True)
    else:
      fields.pop("helper-models", None)
    body = append_log(body, agent, args.action + " helper " + args.helper_id +
                      (" " + json.dumps(models[args.helper_id], sort_keys=True)
                       if args.action == "add" and args.helper_id in models
                       else ""))
  elif command == "dependency":
    forced_action = permission(fields, agent, command, force, unowned=True)
    prerequisite_id(args.prerequisite)
    dependencies = dependency_ids(fields.get("depends-on", ""))
    if args.action == "add":
      if args.prerequisite == args.task:
        raise RecordsError("task cannot depend on itself", 1)
      task_path(root, args.prerequisite)
      dependencies.append(args.prerequisite)
    else:
      if args.prerequisite not in dependencies:
        raise RecordsError("dependency is not declared", 1)
      dependencies.remove(args.prerequisite)
    fields["depends-on"] = joined(dependencies)
    body = append_log(body, agent, args.action.capitalize() +
                      " dependency " + args.prerequisite +
                      (": " + one_line(args.reason) if args.reason else ""))
  elif command == "estimate":
    forced_action = permission(fields, agent, command, force, unowned=True)
    model = model_id(args.model)
    estimates = read_estimates(fields.get("estimates", ""))
    if args.action == "remove":
      if any(value is not None for value in (
          args.wall_seconds, args.tokens, args.wall_unknown,
          args.tokens_unknown)):
        raise RecordsError("estimate remove does not accept metrics", 2)
      if model not in estimates:
        raise RecordsError("model estimate is not recorded", 1)
      del estimates[model]
    else:
      if all(value is None for value in (
          args.wall_seconds, args.tokens, args.wall_unknown,
          args.tokens_unknown)):
        raise RecordsError("estimate set requires at least one metric", 2)
      metrics = estimates.setdefault(model, {})
      for key, value, reason in (
          ("wall-seconds", args.wall_seconds, args.wall_unknown),
          ("tokens", args.tokens, args.tokens_unknown)):
        if value is not None and reason is not None:
          raise RecordsError("choose estimate value or unknown reason", 2)
        if value is not None:
          metrics.pop(key + "-unknown", None)
          metrics[key] = value
        elif reason is not None:
          metrics.pop(key, None)
          metrics[key + "-unknown"] = unknown_reason(reason)
    validate_estimates(estimates)
    fields["estimates"] = json.dumps(estimates, sort_keys=True, allow_nan=False)
    body = append_log(body, agent, args.action.capitalize() + " estimate " +
                      model + (" " + json.dumps(estimates[model], sort_keys=True)
                               if args.action == "set" else "") +
                      (": " + one_line(args.reason)
                               if args.reason else ""))
  elif command == "status":
    old = fields["status"]
    new = args.state
    if new in CLOSED:
      raise RecordsError("use close for a closed status", 1)
    if old == "open" and new != "blocked":
      raise RecordsError("claim before in-progress or in-review", 1)
    if old == "open" and new == "open":
      raise RecordsError("open task is already open", 1)
    if old == "blocked" and live_owner(fields) is None and new != "open":
      raise RecordsError("claim before in-progress", 1)
    if old == "blocked" and live_owner(fields) and new == "open":
      raise RecordsError("use release to open an owned task", 1)
    if old == "blocked" and live_owner(fields) is None and new == "blocked":
      raise RecordsError("blocked task is already blocked", 1)
    if old in ("in-progress", "in-review") and live_owner(fields) is None:
      raise RecordsError("claim expired task before changing status", 1)
    if old in ("in-progress", "in-review") and new == "open":
      raise RecordsError("use release", 1)
    if live_owner(fields):
      forced_action = permission(fields, agent, command, force, helper=True)
    if new == "in-progress" and old != new:
      execution_estimates(fields, args, reuse=True)
    if new == "open":
      fields.pop("execution-model", None)
      fields.pop("estimate-model-unknown", None)
      fields.pop("helper-models", None)
    if new in ("blocked", "open") and not args.reason:
      raise RecordsError("--reason is required", 2)
    fields["status"] = new
    if new == "open":
      fields["owner"] = "none"
      fields["expires"] = ""
      fields["helpers"] = ""
    body = append_log(body, agent, "Status " + old + " -> " + new +
                      (": " + one_line(args.reason) if args.reason else ""))
  elif command == "set":
    no_claim = live_owner(fields) is None
    forced_action = permission(fields, agent, command, force, helper=True,
                               unowned=True)
    if args.review is not None or args.blocked_on_owner == "yes":
      if no_claim and not force:
        raise RecordsError("unowned review or owner block needs --force", 1)
      if no_claim and force:
        forced_action = True
    restricted = any(x is not None for x in (
      args.title, args.priority, args.severity, args.review,
      args.blocked_on_owner, args.produces_changes, args.add_repo,
      args.remove_repo, args.add_check, args.remove_check))
    restricted = restricted or args.storypoints is not None
    if restricted and live_owner(fields) != agent and not no_claim:
      forced_action = permission(fields, agent, command, force)
    for key, value in (("title", args.title), ("priority", args.priority),
                       ("severity", args.severity), ("review", args.review),
                       ("produces-changes", args.produces_changes)):
      if value is not None:
        fields[key] = one_line(value, key)
    if args.storypoints is not None:
      fields["storypoints"] = str(args.storypoints)
    if args.review is not None and args.review not in (
        "n/a", "required", "pending") and not re.fullmatch(
          r"(?:passed|failed) .+", args.review):
      raise RecordsError("invalid review value", 2)
    if args.produces_changes == "no":
      if any(x.startswith("pr:") for x in comma(fields.get("links", ""))):
        raise RecordsError("demote PR links before no-changes", 1)
      if not args.reason:
        raise RecordsError("--reason required for no-changes", 2)
    if args.blocked_on_owner:
      fields["blocked-on-owner"] = (
        "no" if args.blocked_on_owner == "no" else
        "yes -- verified: " + one_line(args.verified or ""))
      if args.blocked_on_owner == "yes" and not args.verified:
        raise RecordsError("--verified required", 2)
    repos = comma(fields.get("repos", ""))
    if args.add_repo:
      repos.append(args.add_repo)
    if args.remove_repo:
      repos = [x for x in repos if x != args.remove_repo]
    fields["repos"] = joined(repos)
    for heading, value in (("Known", args.known), ("Plan", args.plan)):
      if value is not None:
        if value == "-":
          value = sys.stdin.read()
        else:
          one_line(value, heading.lower())
        if any(line.startswith("## ") for line in value.splitlines()):
          raise RecordsError("section text cannot contain headings", 2)
        marker = "## " + heading + "\n"
        if marker not in body:
          raise RecordsError("missing section " + heading, 2)
        start = body.index(marker) + len(marker)
        end = body.find("\n## ", start)
        if end < 0:
          raise RecordsError("missing section after " + heading, 2)
        section = body[start:end].strip("\n")
        body = (body[:start] + "\n" + section +
                ("\n\n" if section and value else "") + value +
                "\n" + body[end:])
    if args.add_check:
      match, _ = checklist(body)
      section = match.group(1).rstrip("\n")
      body = (body[:match.start(1)] + section + "\n- [ ] " +
              one_line(args.add_check) + "\n" + body[match.end(1):])
    if args.remove_check:
      _, lines = checklist(body)
      index = args.remove_check - 1
      if index < 4 or index >= len(lines):
        raise RecordsError("cannot remove fixed or missing check", 1)
      body = replace_check(body, index, None)
    body = append_log(body, agent, "Set task fields" +
                      (": " + args.reason if args.reason else ""))
  elif command == "check":
    forced_action = permission(fields, agent, command, force, helper=True)
    index, line, fixed, key = checklist_item(body, args.item)
    if bool(args.evidence) == bool(args.na):
      raise RecordsError("give --evidence or --na", 2)
    value = one_line(args.evidence if args.evidence else args.na)
    for marker in (" -- evidence: ", ": n/a -- "):
      if marker in value:
        option = "--evidence" if args.evidence else "--na"
        raise RecordsError(option + " cannot contain " + repr(marker), 2)
    if args.na and fields.get("produces-changes") == "yes" and index in (0, 3):
      raise RecordsError("this item needs evidence", 1)
    if args.na:
      replacement = "- [x] " + key + ": n/a -- " + value
    else:
      base = (key + ": " + fixed[1] if fixed else key)
      replacement = "- [x] " + base + " -- evidence: " + value
    body = replace_check(body, index, replacement)
    body = append_log(body, agent, (
      "Rechecked " if line.startswith("- [x] ") else "Checked ") + key +
      (": " + one_line(args.reason) if args.reason else ""))
  elif command == "uncheck":
    if not args.reason.strip():
      raise RecordsError("--reason required", 2)
    forced_action = permission(fields, agent, command, force)
    index, line, fixed, key = checklist_item(body, args.item)
    if not line.startswith("- [x] "):
      raise RecordsError("checklist item is not checked: " + key, 1)
    body = replace_check(body, index, "- [ ] " + (
      key + ": " + fixed[1] if fixed else key))
    body = append_log(body, agent, "Unchecked " + key + ": " +
                      one_line(args.reason))
  elif command == "link":
    forced_action = permission(fields, agent, command, force, helper=True,
                               unowned=True)
    links = comma(fields.get("links", ""))
    if args.pr:
      links.append("pr:" + one_line(args.pr))
      fields["produces-changes"] = "yes"
    elif args.ref:
      links.append("ref:" + one_line(args.ref))
    elif args.doc:
      links.append("doc:" + one_line(args.doc))
    elif args.demote:
      if not (args.reason or "").strip():
        raise RecordsError("--reason required", 2)
      if "pr:" + args.demote not in links:
        raise RecordsError("PR link not found", 1)
      links.remove("pr:" + args.demote)
      links.append("ref:" + args.demote)
    elif args.remove:
      if not (args.reason or "").strip():
        raise RecordsError("--reason required", 2)
      if args.remove in comma(fields.get("related", "")):
        other, (ofields, oorder, obody) = plan.load(args.remove)
        other_forced = False
        if ofields["status"] in LIVE:
          other_forced = permission(ofields, agent, command, force,
                                    helper=True, unowned=True)
        fields["related"] = joined(
          x for x in comma(fields["related"]) if x != args.remove)
        ofields["related"] = joined(
          x for x in comma(ofields.get("related", "")) if x != args.task)
        body = append_log(body, agent, "Removed relation to " +
                          args.remove + ": " + args.reason)
        obody = append_log(obody, agent, "Removed relation to " +
                           args.task + ": " + args.reason)
        if force and forced_action:
          body = forced(body, agent, force)
        if force and other_forced:
          obody = forced(obody, agent, force)
        if force and not (forced_action or other_forced):
          raise RecordsError("--force does not apply to this action", 2)
        heartbeat(fields, agent)
        edits = {
          str(path.relative_to(root)): put_task(fields, order, body),
          str(other.relative_to(root)): put_task(ofields, oorder, obody)}
        return "Unlink " + args.task, edits
      if not any(x.split(":", 1)[-1] == args.remove for x in links):
        raise RecordsError("link not found", 1)
      links = [x for x in links if x.split(":", 1)[-1] != args.remove]
    elif args.related:
      if args.related == args.task:
        raise RecordsError("task cannot relate to itself", 2)
      other, (ofields, oorder, obody) = plan.load(args.related)
      other_forced = False
      if ofields["status"] in LIVE:
        other_forced = permission(ofields, agent, command, force,
                                  helper=True, unowned=True)
      fields["related"] = joined(comma(fields.get("related", "")) +
                                 [args.related])
      ofields["related"] = joined(comma(ofields.get("related", "")) +
                                  [args.task])
      obody = append_log(obody, agent, "Related to " + args.task)
      body = append_log(body, agent, "Related to " + args.related)
      heartbeat(fields, agent)
      if force and forced_action:
        body = forced(body, agent, force)
      if force and other_forced:
        obody = forced(obody, agent, force)
      if force and not (forced_action or other_forced):
        raise RecordsError("--force does not apply to this action", 2)
      edits = {str(path.relative_to(root)): put_task(fields, order, body),
               str(other.relative_to(root)):
               put_task(ofields, oorder, obody)}
      return "Link " + args.task, edits
    fields["links"] = joined(links)
    body = append_log(body, agent, "Updated links" +
                      (": " + args.reason if args.reason else ""))
  elif command == "log":
    text = args.text
    if args.request == "helper":
      text = "Request helper: " + text
    owner = live_owner(fields)
    if ((owner and owner != agent and agent not in comma(
        fields.get("helpers", ""))) or
        (owner is None and fields.get("owner") != "none")):
      text += " (not owner)"
    recipients = (comma(args.to) if args.to else
                  [owner] if args.request == "helper" and owner else None)
    body = append_log(body, agent, text, recipients)
  elif command == "reopen":
    if not args.reason.strip():
      raise RecordsError("--reason required", 2)
    if fields["status"] not in CLOSED:
      raise RecordsError("task is already live", 1)
    old = fields["closed"]
    fields["status"] = "open"
    fields["owner"] = "none"
    fields["expires"] = ""
    fields["helpers"] = ""
    fields.pop("execution-model", None)
    fields.pop("estimate-model-unknown", None)
    fields.pop("helper-models", None)
    fields["closed"] = ""
    body = append_log(body, agent, "Reopened from " + old + ": " +
                      one_line(args.reason))
  else:
    raise RecordsError("unsupported task operation", 2)
  if force and forced_action:
    body = forced(body, agent, force)
  elif force:
    raise RecordsError("--force does not apply to this action", 2)
  if command not in ("release", "handoff", "close", "reopen"):
    heartbeat(fields, agent)
  relative = str(path.relative_to(root))
  edits = {relative: None} if command == "reopen" else {}
  target = path.name if command == "reopen" else relative
  edits[target] = put_task(fields, order, body)
  return command.capitalize() + " " + args.task, edits


def close_task(plan, args, agent):
  root, changes = plan.root, plan.changes
  path, (fields, order, body) = plan.load(args.task)
  if fields["status"] in CLOSED:
    raise RecordsError("task is already closed", 1)
  if args.state not in CLOSED:
    raise RecordsError("invalid close state", 2)
  if args.state != "done" and not args.reason:
    raise RecordsError("--reason required", 2)
  if args.state == "superseded" and not args.by:
    raise RecordsError("superseded requires --by", 2)
  if args.state == "done" and args.force:
    raise RecordsError("done cannot be forced; use cancelled or superseded "
                       "with a reason", 2)
  problems = []
  try:
    overridden = permission(fields, agent, "close", args.force)
  except RecordsError as exc:
    if exc.code != 1:
      raise
    overridden = False
    problems.append(str(exc))
  if args.force and not overridden and not problems:
    raise RecordsError("--force does not apply to this action", 2)
  open_records, readiness = close_problems(
    fields, body, changes, args.task, args.state, agent, plan.entries)
  problems.extend(readiness)
  target_id = args.transfer or args.by
  if open_records and args.state == "done" and not args.transfer:
    entries = [str(p.relative_to(changes)) for p, _ in open_records
               if p.parent.name == "entries"]
    mistakes = [str(p.relative_to(changes)) for p, _ in open_records
                if p.parent.name != "entries"]
    how = []
    if entries:
      how.append("close entries with agent-changelog --agent " + agent +
                 " close PATH --what TEXT")
    if mistakes:
      how.append("settle mistakes with agent-changelog --agent " + agent +
                 " mistake update PATH --status mitigated (or resolved)")
    problems.append(
      "open associated records: " + ", ".join(entries + mistakes) + "; " +
      "; ".join(how) + "; or pass --transfer T-NNNN")
  if problems:
    raise RecordsError(close_refusal(args.task, args.state, problems), 1)
  if open_records and not target_id:
    raise RecordsError("open records require --transfer or closure", 1)
  task_edits = {}
  if target_id:
    if target_id == args.task:
      raise RecordsError("cannot transfer to same task", 2)
    target_path, (target, target_order, target_body) = plan.load(
      target_id, archived=False)
    if target["status"] in CLOSED:
      raise RecordsError("transfer target is archived", 1)
    transferred = []
    from agent_records_changelog import ENTRY_ORDER, MISTAKE_ORDER
    for record_path, record in open_records:
      relative = str(record_path.relative_to(changes))
      raw = plan.entries.get(relative)
      record_fields, record_order, record_body = parse_document(
        record_path.read_bytes() if raw is None else raw)
      record_fields["tasks"] = joined(
        target_id if value == args.task else value
        for value in comma(record_fields.get("tasks", "")))
      canonical = (ENTRY_ORDER if record_path.parent.name == "entries"
                   else MISTAKE_ORDER)
      plan.entries[relative] = render_document(
        record_fields, list(canonical) + [k for k in record_order
                                          if k not in canonical], record_body)
      transferred.append(relative)
    if transferred:
      target_body = append_log(target_body, agent,
                               "Transferred from " + args.task + ": " +
                               ", ".join(transferred) + "; reason: " +
                               (args.reason or ("completed"
                                                if args.state == "done"
                                                else "superseded")))
      task_edits[str(target_path.relative_to(root))] = put_task(
        target, target_order, target_body)
  fields["status"] = args.state
  fields["owner"] = "none"
  fields["expires"] = ""
  fields["helpers"] = ""
  fields.pop("helper-models", None)
  fields["closed"] = (stamp() + " by " + agent + " -- " + args.state +
                      ": " + one_line(args.reason or "completed"))
  body = append_log(body, agent, "Closed " + args.state + ": " +
                    (args.reason or "completed"))
  if overridden:
    body = forced(body, agent, args.force)
  task_edits[str(path.relative_to(root))] = None
  task_edits["archive/" + path.name] = put_task(fields, order, body)
  return "Close " + args.task, task_edits


def format_task(fields):
  remaining = ""
  if fields.get("owner") != "none" and fields.get("expires"):
    expiry = parse_time(fields["expires"])
    remaining = (" EXPIRED" if expiry <= now() else
                 " " + str(int((expiry - now()).total_seconds() // 60)) + "m")
  return (fields["id"] + " " + fields["priority"] + " " + fields["status"] +
          " " + fields["owner"] + remaining + " " + fields["title"])


SHOW_TAIL = 20
SHOW_ASSOCIATIONS = 10


def bad_cursor(value, task):
  return RecordsError(
    "invalid cursor " + repr(value) + ": --after takes the N:HASH value a "
    "previous show or watch printed as 'cursor:', not a log index or time; "
    "run agent-task show " + task + " to get the current one", 2)


def task_read(root, changes, args, authoritative=True):
  command = args.command
  if command in ("show", "watch"):
    path = task_path(root, args.task)
    fields, _, body = read_task(path)
    related = associations(changes, args.task) if command == "show" else []
    if command == "show":
      preamble, lines = split_task_log(body)
      current = cursor(lines)
      if args.after:
        if not re.fullmatch(r"\d+:[0-9a-f]{16}", args.after):
          raise bad_cursor(args.after, args.task)
        fresh = unread_positions(root, args.task, lines, args.after)
        if fresh is None:
          raise RecordsError(
            "log rewritten since cursor " + args.after + "; earlier "
            "entries changed, so re-read with agent-task show " + args.task +
            " --full and use the cursor it prints", 5)
        lines = [lines[index] for index in fresh]
        body = preamble + "## Log\n" + "\n".join(lines) + "\n"
      if args.no_messages:
        body, lines = preamble, []
      compact = not (args.json or args.after or args.no_messages or
                     getattr(args, "full", False))
      notes = []
      if compact:
        tail = max(0, getattr(args, "tail", SHOW_TAIL))
        older = max(0, len(lines) - tail)
        if older:
          body = (preamble + "## Log\n" +
                  "\n".join(lines[older:]) + "\n")
          notes.append(f"({older} earlier log entries omitted; --full "
                       "prints all, --after CURSOR prints newer ones)")
        if len(related) > SHOW_ASSOCIATIONS:
          notes.append(f"({len(related) - SHOW_ASSOCIATIONS} older "
                       "associations omitted; --full lists all)")
          related = sorted(related, key=lambda r: r[0].name)[
            -SHOW_ASSOCIATIONS:]
      if args.json:
        print(json.dumps({"fields": fields, "body": body, "log": lines,
                          "changes": [{"path": str(p.relative_to(changes)),
                                       "status": f.get("status")}
                                      for p, f in related],
                          "cursor": current,
                          "authoritative": authoritative}))
      else:
        prefix = "" if authoritative else "UNVERIFIED "
        for line in (put_task(fields, ORDER, body).decode().rstrip() +
                     "\n" + "\n".join(str(p.relative_to(changes)) +
                     " " + f.get("status", "") for p, f in related) +
                     "".join("\n" + n for n in notes) +
                     "\ncursor: " + current).splitlines():
          print(prefix + line)
    else:
      return fields, body
  elif command in ("list", "next"):
    dependencies = dependency_inventory(root)[0] if command == "next" else {}
    repos = list(getattr(args, "repo", None) or [])
    if getattr(args, "here", False):
      here = repo_key()
      if not here:
        raise RecordsError("--here requires a git checkout", 2)
      repos.append(here)
    rows = []
    for path in task_files(root, args.archived or args.all if command == "list"
                           else False):
      fields, _, _ = read_task(path)
      if command == "list":
        if args.status and fields["status"] != args.status:
          continue
        if args.owner and fields["owner"] != args.owner:
          continue
        if args.unowned and live_owner(fields):
          continue
        if args.archived and path.parent.name != "archive":
          continue
      record_repos = comma(fields.get("repos", ""))
      if repos and not any((r == "none" and not record_repos) or
                           r in record_repos for r in repos):
        continue
      if command == "next" and not task_available(dependencies, fields):
        continue
      rows.append(fields)
    rows.sort(key=lambda f: (("P0", "P1", "P2", "P3", "unset").index(
      f.get("priority", "unset")), f["id"]))
    if command == "next":
      rows = rows[:1]
    if getattr(args, "json", False):
      print(json.dumps({"authoritative": authoritative, "tasks": rows}))
    else:
      for fields in rows:
        print(("" if authoritative else "UNVERIFIED ") + format_task(fields))
        if getattr(args, "with_changes", False):
          for path, change in associations(changes, fields["id"]):
            print(("" if authoritative else "UNVERIFIED ") + "  " +
                  str(path.relative_to(changes)) + " " + change["status"])


def watch_task(root, changes, args):
  timeout = duration(args.timeout, "timeout")
  pending_wait = pending_seconds(args.pending_wait)
  interval = duration(args.interval, "interval")
  if interval < 1:
    raise RecordsError("interval must be at least 1 second", 2)
  if args.after and not re.fullmatch(r"\d+:[0-9a-f]{16}", args.after):
    raise bad_cursor(args.after, args.task)
  if args.until and not (
      args.until in ("closed", "message", "change") or
      re.fullmatch(r"status=(?:open|in-progress|in-review|blocked|done|"
                   r"cancelled|abandoned|superseded)", args.until) or
      re.fullmatch(r"owner=[A-Za-z0-9._@:-]{1,64}", args.until)):
    raise RecordsError("invalid --until condition", 2)
  if args.until == "message" and not args.for_id:
    raise RecordsError("message requires --for", 2)
  deadline = time.monotonic() + timeout
  previous = args.after
  previous_fields = None
  while True:
    with record_locks(root, changes, wait=args.wait,
                      unlocked=args.unlocked,
                      pending_wait=pending_wait) as authoritative:
      fields, body = task_read(root, changes, args, authoritative)
      lines = log_lines(body)
      printed_cursor = False
      fresh = []
      if previous:
        fresh = unread_positions(root, args.task, lines, previous)
        if fresh is None:
          prefix = "" if authoritative else "UNVERIFIED "
          print(prefix + "log rewritten since cursor")
          for line in lines:
            print(prefix + line)
          print(prefix + "cursor: " + cursor(lines))
          return 5
      else:
        print(("" if authoritative else "UNVERIFIED ") +
              "cursor: " + cursor(lines))
        printed_cursor = True
      new_lines = [lines[index] for index in fresh]
      changed = []
      if previous_fields is not None:
        changed = [key for key in fields if fields.get(key) !=
                   previous_fields.get(key)]
        for key in changed:
          if not args.for_id or key in ("status", "owner", "helpers", "closed"):
            print(("" if authoritative else "UNVERIFIED ") + args.task +
                  " " + key + ": " + fields.get(key, ""))
      for line in new_lines:
        if not args.for_id or addressed(line, args.for_id):
          print(("" if authoritative else "UNVERIFIED ") +
                args.task + " " + line)
      current = cursor(lines)
      until = args.until
      met = ((until == "closed" and fields["status"] in CLOSED) or
             (until and until.startswith("status=") and
              fields["status"] == until[7:]) or
             (until and until.startswith("owner=") and
              fields["owner"] == until[6:]) or
             (until == "change" and bool(new_lines or changed)) or
             (until == "message" and any(
               addressed(line, args.for_id)
               for line in new_lines)))
      if met and (authoritative or until in ("change", "message")):
        if not printed_cursor:
          print(("" if authoritative else "UNVERIFIED ") +
                "cursor: " + current)
        return 0
      previous = current
      previous_fields = dict(fields)
    if time.monotonic() >= deadline:
      print(("" if authoritative else "UNVERIFIED ") +
            "cursor: " + previous)
      return 4
    time.sleep(min(interval, deadline - time.monotonic()))


def validate_task_post(root, edits, touched, paths=None, *, check_layout=True):
  errors = lint_tasks(root, overrides=edits, touched=touched, paths=paths,
                      check_layout=check_layout)
  if errors:
    raise RecordsError("task post-state fails lint: " +
                       "; ".join(errors), 1)


def lint_tasks(root, changes=None, overrides=None, touched=None, paths=None,
               *, check_layout=True, published=None):
  overrides = overrides or {}
  errors = lint_layout(root, "tasks") if check_layout else []
  highest = 0
  graph = {}
  if paths is None:
    paths = {p.relative_to(root).as_posix(): p
             for p in task_files(root, True)}
    for relative, data in overrides.items():
      if relative == ".next-id":
        continue
      if data is None:
        paths.pop(relative, None)
      else:
        paths[relative] = root / relative
  # Index filenames without opening unrelated documents. Check global
  # allocation invariants even on a single append.
  by_id = {}
  for path in paths.values():
    ident = "-".join(path.name.split("-", 2)[:2])
    if ident in by_id:
      errors.append(str(path) + ": duplicate task ID " + ident +
                    ". See docs/records.md to renumber the local task.")
    by_id[ident] = path
    highest = max(highest, int(ident[2:]))

  def read_current(path):
    relative = path.relative_to(root).as_posix()
    return read_task(path, overrides.get(relative))

  def published_links(path, fields):
    # Compare both ends. A local removal of the reverse link creates
    # the same error on a completely unchanged source document.
    if published is None:
      return False
    matches = [name for name in (path.name, "archive/" + path.name)
               if name in published.entries]
    if len(matches) != 1:
      return False
    prior = read_task(path, published.get(matches[0]))[0]
    return prior.get("related", "") == fields.get("related", "")

  check = sorted(paths.values() if touched is None else
                 (paths[key] for key in touched if key in paths))
  queued = set(check)
  # Follow dependencies iteratively, including through archived tasks.
  # Any new cycle must be reachable from an edited task.
  for path in check:
    try:
      fields, _, body = read_current(path)
      for key in ORDER:
        if key not in fields and key not in OPTIONAL:
          errors.append(str(path) + ": missing " + key)
      dependencies = dependency_ids(fields.get("depends-on", ""))
      graph[fields["id"]] = dependencies
      for dependency in dependencies:
        target = by_id.get(dependency)
        if target and target not in queued:
          queued.add(target)
          check.append(target)
      read_estimates(fields.get("estimates", ""))
      helper_models = read_helper_models(fields.get("helper-models", ""))
      if set(helper_models) - set(comma(fields.get("helpers", ""))):
        errors.append(str(path) + ": model selection for unregistered helper")
      if fields.get("execution-model"):
        model_id(fields["execution-model"])
      if fields.get("estimate-model-unknown"):
        unknown_reason(fields["estimate-model-unknown"])
        if fields.get("execution-model"):
          errors.append(str(path) + ": execution model also marked unknown")
      if fields.get("storypoints", "") not in ("",) + STORYPOINTS:
        errors.append(str(path) + ": invalid storypoints")
      if fields.get("status") not in LIVE + CLOSED:
        errors.append(str(path) + ": invalid status")
      if fields["status"] in CLOSED and path.parent.name != "archive":
        errors.append(str(path) + ": closed task is not archived")
      if fields["status"] in LIVE and path.parent.name == "archive":
        errors.append(str(path) + ": live task is archived")
      if fields.get("priority") not in ("unset", "P0", "P1", "P2", "P3"):
        errors.append(str(path) + ": invalid priority")
      if fields.get("severity") not in (
          "unset", "n/a", "S1", "S2", "S3", "S4"):
        errors.append(str(path) + ": invalid severity")
      if fields.get("produces-changes") not in ("yes", "no"):
        errors.append(str(path) + ": invalid produces-changes")
      review = fields.get("review", "")
      if review not in ("n/a", "required", "pending") and not re.fullmatch(
          r"(?:passed|failed) .+", review):
        errors.append(str(path) + ": invalid review")
      block = fields.get("blocked-on-owner", "")
      if block != "no" and not re.fullmatch(
          r"yes -- verified: .+", block):
        errors.append(str(path) + ": invalid blocked-on-owner")
      if fields["status"] == "open" and fields["owner"] != "none":
        errors.append(str(path) + ": open task has owner")
      if fields["owner"] == "none" and (fields.get("expires") or
                                        fields.get("helpers")):
        errors.append(str(path) + ": unowned task has claim fields")
      if fields["owner"] != "none" and not fields.get("expires"):
        errors.append(str(path) + ": owned task lacks expiry")
      if fields["owner"] != "none" and not re.fullmatch(
          r"[A-Za-z0-9._@:-]{1,64}", fields["owner"]):
        errors.append(str(path) + ": invalid owner")
      if any(not re.fullmatch(r"[A-Za-z0-9._@:-]{1,64}", helper)
             for helper in comma(fields.get("helpers", ""))):
        errors.append(str(path) + ": invalid helper")
      if fields["status"] in ("in-progress", "in-review") and fields[
          "owner"] == "none":
        errors.append(str(path) + ": owned status lacks owner")
      if fields["status"] in CLOSED and not fields.get("closed"):
        errors.append(str(path) + ": missing closed field")
      if fields["status"] in LIVE and fields.get("closed"):
        errors.append(str(path) + ": live task has closed field")
      _, checks = checklist(body)
      for index, (key, label) in enumerate(FIXED):
        if index >= len(checks) or not re.match(
            r"- \[[ x]\] " + re.escape(key) + r": ", checks[index]):
          errors.append(str(path) + ": missing fixed check " + key)
      if fields.get("expires"):
        parse_time(fields["expires"])
      if fields.get("created"):
        parse_time(fields["created"].split(" by ", 1)[0])
      for link in comma(fields.get("links", "")):
        if not re.fullmatch(r"(?:pr|ref|doc):.+", link):
          errors.append(str(path) + ": invalid link")
      for line in log_lines(body):
        prefix, separator, message = line[2:].partition(" -- ")
        match = re.fullmatch(
          r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}) "
          r"[A-Za-z0-9._@:-]{1,64}"
          r"(?: -> [A-Za-z0-9._@:-]{1,64}"
          r"(?:,[A-Za-z0-9._@:-]{1,64})*)?", prefix)
        if not separator or not message or not match:
          errors.append(str(path) + ": invalid log line")
        else:
          try:
            parse_time(match.group(1))
          except RecordsError:
            errors.append(str(path) + ": invalid log timestamp")
      for related in comma(fields.get("related", "")):
        try:
          if related not in by_id:
            raise RecordsError("missing related task", 1)
          other, _, _ = read_current(by_id[related])
          if fields["id"] not in comma(other.get("related", "")):
            if (published_links(path, fields) and
                published_links(by_id[related], other)):
              source, target = fields, other
              if source["status"] in CLOSED:
                source, target = target, source
              advice = ("Both tasks are closed. Coordinate a link repair."
                        if source["status"] in CLOSED else
                        f"Run agent-task --agent ID link {source['id']} "
                        f"--related {target['id']}")
              print("Warning: asymmetric related already upstream. " + advice,
                    file=sys.stderr)
            else:
              errors.append(str(path) + ": asymmetric related")
        except RecordsError:
          errors.append(str(path) + ": missing related task")
    except (RecordsError, KeyError, UnicodeDecodeError) as exc:
      errors.append(str(path) + ": " + str(exc))
  # Iterative traversal keeps long dependency chains independent of recursion.
  visited = set()
  active = set()
  for ident, dependencies in graph.items():
    for dependency in dependencies:
      if dependency not in graph:
        errors.append(ident + ": missing dependency " + dependency)
    stack = [(ident, False)]
    while stack:
      node, leaving = stack.pop()
      if leaving:
        active.discard(node)
        visited.add(node)
      elif node in active:
        errors.append("dependency cycle involving " + node)
      elif node not in visited:
        active.add(node)
        stack.append((node, True))
        stack.extend((dependency, False) for dependency in
                     graph.get(node, []) if dependency in graph)
  try:
    counter_raw = overrides.get(".next-id")
    counter = int((counter_raw.decode() if counter_raw is not None else
                   (root / ".next-id").read_text()).strip())
    if counter <= highest:
      errors.append(".next-id must exceed every task ID")
  except (OSError, ValueError):
    errors.append("invalid .next-id")
  return errors
