"""Waiting for a steamos device: the line for its lease, guarded commands.

Imported by steamos_lease; `call` runs one lease action on the device. Every
wait here polls: nothing runs on the device or the host between two calls.
"""
import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid

# The device script ignores records left untouched for this long.
LIFE = 180
NEXT_POLL, LINE_POLL, BUSY_POLL, BEAT = 10, 30, 1, 60
CALL_TIMEOUT = 30
CLEANUP_LIMIT, CLEANUP_TRIES, CLEANUP_POLL = 30, 10, 3
WAIT_LIMIT = 24 * 3600
TAKEN = ('took', 'refreshed', 'reclaimed')
TRANSIENT = ('busy', 'gone')
SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


class Interrupted(Exception):
  pass


class Signals:
  """Holds a signal back until the device call in progress has an answer."""

  def __init__(self):
    self.caught = []
    self.pausing = False
    self.child = None

  def handle(self, signum, _frame):
    self.caught.append(signum)
    if self.child is not None:
      self.forward(signum)
    if self.pausing:
      self.pausing = False
      raise Interrupted

  def forward(self, signum):
    # A terminal sends SIGINT to the child itself.
    if signum != signal.SIGINT or not os.isatty(0):
      self.child.send_signal(signum)

  def check(self):
    if self.caught:
      raise Interrupted

  def pause(self, seconds):
    try:
      self.pausing = True
      self.check()
      time.sleep(seconds)
    finally:
      self.pausing = False


@contextlib.contextmanager
def held_signals():
  signals = Signals()
  previous = {number: signal.getsignal(number) for number in SIGNALS}
  previous = {number: handler for number, handler in previous.items()
              if handler != signal.SIG_IGN}
  for number in previous:
    signal.signal(number, signals.handle)
  try:
    yield signals
  finally:
    for number, handler in previous.items():
      signal.signal(number, handler)


def iso(epoch):
  return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(int(epoch)))


def scaled(seconds):
  """The pause to use: tests set their own, nothing else does."""
  test_pause = os.environ.get('STEAMOS_TEST_POLL_SECONDS')
  return float(test_pause) if test_pause else seconds


def say(text):
  print(f'steamos: {text}', file=sys.stderr, flush=True)


def leave(call, ticket, api):
  """Remove what the ticket left on the device, or say that it lapses."""
  problem = 'the device is busy'
  deadline = time.monotonic() + CLEANUP_LIMIT
  for _ in range(CLEANUP_TRIES):
    left = deadline - time.monotonic()
    if left <= 0:
      break
    pause = BUSY_POLL
    try:
      reply = call('leave', ticket=ticket, timeout=left)
    except api.Failure as failure:
      problem = str(failure)
      pause = CLEANUP_POLL
    else:
      if reply['result'] == 'left':
        return
    time.sleep(scaled(pause))
  say(f'could not clean up on the device ({problem}); a waiting ticket or '
      'guard record lapses by itself in 3 minutes, but check '
      '`steamos lease show` for a lease of yours')


def poll(call, action, ticket, wait, api, signals, notice):
  """Repeat ACTION until it settles, the wait ends or a signal comes.

  Returns the last reply. `notice` turns a reply into the text to print
  while waiting; it is printed when it changes.
  """
  deadline = time.monotonic() + (wait or 0)
  reached = order = said = reply = None
  busy = 0
  while True:
    pause = NEXT_POLL
    try:
      reply = call(action, ticket=ticket, order=order, timeout=CALL_TIMEOUT)
    except api.Failure as failure:
      if failure.code != api.UNREACHABLE or reached is None or \
          time.monotonic() - reached > LIFE or time.monotonic() >= deadline:
        # Whether there can be anything to clean up on the device.
        failure.started = failure.started or reached is not None
        raise
    else:
      reached = time.monotonic()
      result = reply['result']
      own = next((t for t in reply['line'] if t['id'] == ticket), None)
      if own:
        order = own['since']
        pause = NEXT_POLL if own['place'] == 1 else LINE_POLL
      if result in TRANSIENT:
        pause = BUSY_POLL
        busy += 1
      elif result not in ('held', 'line', 'guarded', 'timing'):
        return reply
      # A moment's contention is no refusal, even without --wait.
      grace = wait is None and result in TRANSIENT and busy < 5
      if time.monotonic() >= deadline and not grace:
        return reply
      text = notice(reply, own)
      if result not in TRANSIENT and text != said:
        say(text)
        said = text
    signals.check()
    pause = scaled(pause)
    if wait is not None:
      pause = min(pause, max(0, deadline - time.monotonic()))
    signals.pause(pause)
    # A call may outlast the limit, but none starts after it.
    if wait is not None and time.monotonic() >= deadline:
      return reply


def interrupted(signals, api, what):
  signum = signals.caught[0]
  return api.Failure(128 + signum,
                     f'{signal.Signals(signum).name}: {what}')


def held_text(lease):
  expires = lease.get('expires')
  end = iso(expires) if isinstance(expires, int) else 'an unknown time'
  return (f'held by {lease.get("holder")} for "{lease.get("purpose")}", '
          f'until {end}')


def busy_text(lease):
  return 'running guarded commands: ' + '; '.join(
    f'{g["purpose"]} of {g["holder"]}' for g in lease['guarded'])


def timing_held(lease):
  return lease.get('kind') == 'timing' and lease.get('state') != 'reclaimable'


def guard_text(name, lease):
  if timing_held(lease):
    return f'The {name} has a timing lease, {held_text(lease)}.'
  waiting = next((t for t in lease['line'] if t['kind'] == 'timing'), None)
  who = waiting['holder'] if waiting else 'another agent'
  return (f'The {name} is about to be timed by {who}, who waits only for '
          'running guarded commands.')


def take(call, wait, name, api):
  """Stand in the line until the lease is ours; the last reply."""
  ticket = uuid.uuid4().hex

  def notice(reply, own):
    text = f'Place {own["place"]} in the {name} line' if own else \
      f'Waiting for the {name}'
    if reply['result'] == 'guarded':
      return f'{text}; {busy_text(reply)}'
    if reply['result'] == 'held':
      return f'{text}; {held_text(reply)}'
    return text

  with held_signals() as signals:
    settled = False
    try:
      reply = poll(call, 'take', ticket, wait, api, signals, notice)
      settled = reply['result'] in TAKEN
      if settled:
        signals.check()
      return reply
    except api.Failure as failure:
      settled = not failure.started
      raise
    except Interrupted:
      settled = False
      raise interrupted(signals, api, f'left the {name} line')
    finally:
      if not settled:
        leave(call, ticket, api)


def guard(call, command, wait, name, api):
  """Check for a timing lease; run COMMAND, on this host, without one.

  A COMMAND that waits has a place in the line, before later timings.
  Returns the last reply and the command's exit status, if it ran.
  """
  ticket = uuid.uuid4().hex if command else None

  def notice(reply, own):
    place = f'Place {own["place"]} in the {name} line. ' if own else ''
    return place + guard_text(name, reply)

  with held_signals() as signals:
    recorded = bool(ticket)
    try:
      reply = poll(call, 'guard', ticket, wait, api, signals, notice)
      if reply['result'] != 'clear' or not command:
        return reply, None
      signals.check()
      since = next((g['since'] for g in reply['guarded']
                    if g['id'] == ticket), None)
      return reply, run(call, command, ticket, signals, since)
    except api.Failure as failure:
      recorded = recorded and failure.started
      raise
    except Interrupted:
      raise interrupted(signals, api, 'stopped before the command')
    finally:
      if recorded:
        leave(call, ticket, api)


def beat(call, ticket, since):
  """Renew the guard record, with its start; the problem, if that fails."""
  for _ in range(5):
    try:
      reply = call('beat', ticket=ticket, order=since, timeout=CALL_TIMEOUT)
    except Exception as error:  # The command goes on whatever happens here.
      return error
    result = reply['result']
    if result == 'beating':
      return held_text(reply) if timing_held(reply) else None
    if result != 'busy':
      break
    time.sleep(scaled(BUSY_POLL))
  return result


def run(call, command, ticket, signals, since=None):
  try:
    child = signals.child = subprocess.Popen(command)
    for signum in list(signals.caught):  # Those that came while it started.
      signals.forward(signum)
  except OSError as error:
    say(f'cannot run {command[0]}: {error.strerror}')
    return 127 if isinstance(error, FileNotFoundError) else 126
  warned = False
  while True:
    try:
      code = child.wait(timeout=scaled(BEAT))
      return code if code >= 0 else 128 - code
    except subprocess.TimeoutExpired:
      pass
    problem = beat(call, ticket, since)
    if problem and not warned:
      say('the guard no longer protects this command from a timing lease: '
          f'{problem}')
    warned = bool(problem)
