"""Writer progress under continuous shared records traffic."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import subprocess
import sys
import threading
import time

from tests.agent_records_support import BIN, RecordsFixture

sys.path.insert(0, str(BIN))
import agent_records_core as core


class RecordsLocksTest(RecordsFixture):
  def test_writer_drains_overlapping_readers(self):
    self.init()
    roots = [self.tasks, self.changes]
    ready = threading.Barrier(4, timeout=5)
    turn = threading.Barrier(3, timeout=5)

    def readers(index):
      # Rotate one reader per round. Two others still hold their
      # snapshots until admission is refused, regardless of scheduling.
      first = True
      try:
        while True:
          with core.locks(roots, wait=0):
            if first:
              ready.wait()
              first = False
            while True:
              time.sleep(.01)
              turn.wait()
              index = (index + 1) % 3
              if index == 0:
                break
      except core.RecordsError as exc:
        self.assertIn("retry", str(exc))
        turn.abort()
      except threading.BrokenBarrierError:
        if first:
          raise

    with ThreadPoolExecutor(max_workers=3) as pool:
      workers = [pool.submit(readers, i) for i in range(3)]
      try:
        ready.wait()
        with core.locks(roots, [self.changes], wait=2):
          for worker in workers:
            worker.result(timeout=2)
      finally:
        turn.abort()

  def test_intent_blocks_admission_and_releases_earlier_root(self):
    self.init()
    intent = self.changes / ".git" / "records.write-intent"
    with intent.open("r+b") as gate:
      fcntl.flock(gate, fcntl.LOCK_EX)
      for writes in ([], [self.tasks, self.changes]):
        with self.assertRaisesRegex(core.RecordsError, "lock held.*retry"):
          with core.locks([self.tasks, self.changes], writes, wait=0):
            self.fail("passed an exclusive gate")
        with core.locks([self.tasks], [self.tasks], wait=0):
          pass
    with core.locks([self.tasks, self.changes], [self.changes], wait=0):
      pass

  def test_legacy_read_and_doctor_provisioning(self):
    self.init()
    gates = []
    for root, key in ((self.tasks, "AGENT_TASKS_DIR"),
                      (self.changes, "AGENT_CHANGELOG_DIR")):
      # A legacy store has only the main lock.
      clone = root.with_name(root.name + "-clone")
      subprocess.run(["git", "clone", "-q", root, clone], check=True,
                     env=self.env)
      (clone / ".records.lock").touch()
      self.env[key] = str(clone)
      gates.append(clone / ".git" / "records.write-intent")
    self.run_cmd("agent-task", "list")
    self.assertFalse(any(path.exists() for path in gates))
    self.run_cmd("agent-task", "doctor")
    self.assertTrue(all(path.is_file() for path in gates))

  def test_normal_exit_unlocks_even_with_inherited_descriptors(self):
    self.init()
    with core.locks([self.tasks], [self.tasks]):
      child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE, pass_fds=core.HELD_LOCKS.get())
    with child:
      with core.locks([self.tasks], [self.tasks], wait=0):
        self.assertIsNone(child.poll())

  def test_writer_timeout_reopens_admission(self):
    self.init()
    with core.locks([self.tasks]):
      with self.assertRaisesRegex(core.RecordsError, "lock held.*retry"):
        with core.locks([self.tasks], [self.tasks], wait=0):
          self.fail("writer passed an active reader")
      with core.locks([self.tasks], wait=0):
        pass
