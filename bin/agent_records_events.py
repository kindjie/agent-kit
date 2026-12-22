"""Read-only batches with resumable per-task log and header cursors."""
import hashlib
import json
import re
import sys
import time

from agent_records_core import (
  RecordsError, duration, pending_seconds, record_locks,
)
from agent_records_tasks import (
  addressed, cursor, live_owner, log_lines, read_task, task_path,
  unread_positions,
)


def snapshot(root, tasks, actionable=False):
  result = {}
  for ident in tasks:
    fields, _, body = read_task(task_path(root, ident))
    lines = log_lines(body)
    observed = fields
    if actionable:
      observed = {key: value for key, value in fields.items() if key != 'expires'}
      # Derive liveness on every poll, including when the file never changes.
      # Reuse ownership semantics rather than inventing a second lease clock.
      observed = [observed, live_owner(fields)]
    header = hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()
    result[ident] = (lines, fields, {'log': cursor(lines), 'header': header})
  return result


def events(root, changes, args):
  if args.unlocked:
    raise RecordsError('events requires verified reads', 2)
  tasks = sorted(set(args.tasks))
  timeout = duration(args.timeout, 'timeout')
  interval = duration(args.interval, 'interval')
  pending_wait = pending_seconds(args.pending_wait)
  if interval < 1:
    raise RecordsError('interval must be at least 1 second', 2)
  previous = None
  if args.after is not None:
    try:
      previous = json.loads(args.after)
      if not isinstance(previous, dict) or not previous:
        raise ValueError()
      for ident, item in previous.items():
        if (not re.fullmatch(r'T-[0-9]{4,}', ident) or
            not isinstance(item, dict) or set(item) != {'log', 'header'} or
            not isinstance(item['log'], str) or
            not re.fullmatch(r'\d+:[0-9a-f]{16}', item['log']) or
            not isinstance(item['header'], str) or
            not re.fullmatch(r'[0-9a-f]{64}', item['header'])):
          raise ValueError()
    except (ValueError, TypeError):
      raise RecordsError(
        'invalid cursor: --after takes the JSON "cursor" object printed '
        'by a previous events call', 2)
  deadline = time.monotonic() + timeout
  while True:
    batch, rewritten, current = [], [], {}
    with record_locks(root, changes, wait=args.wait,
                      pending_wait=pending_wait):
      for ident, (lines, fields, mark) in snapshot(
          root, tasks, args.actionable).items():
        current[ident] = mark
        if previous is None or ident not in previous:
          continue
        old = previous[ident]
        fresh = unread_positions(root, ident, lines, old['log'])
        if fresh is None:
          rewritten.append(ident)
          continue
        new = [line for line in (lines[index] for index in fresh)
               if not args.for_id or addressed(line, args.for_id)]
        if new or mark['header'] != old['header']:
          batch.append({'task': ident, 'log': new,
                        'fields': fields if mark['header'] != old['header']
                        else {}})
    expired = time.monotonic() >= deadline
    if previous is None or batch or rewritten or expired:
      if previous is None:
        print('agent-task events: immediate baseline only. '
              'Pass the cursor to --after to wait.', file=sys.stderr)
      print(json.dumps({'schema_version': 1, 'cursor': current,
                        'events': batch, 'rewritten': rewritten}, sort_keys=True))
      return 5 if rewritten else (4 if expired and not batch else 0)
    previous = current
    time.sleep(min(interval, max(0, deadline - time.monotonic())))
