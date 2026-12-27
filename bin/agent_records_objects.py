"""Read and write records commits as Git objects, without a checkout.

Commits never change, so nothing here needs a records lock.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections import OrderedDict
from pathlib import Path

from agent_records_core import RecordsError, git, git_paths, undecodable

# Each tree holds an entry for every file, and a replay makes one per commit.
KEEP_TREES = 8


class Tree:
  """The files of one commit: {path: (mode, blob ID)}."""

  def __init__(self, store, entries):
    self.store, self.entries = store, entries
    self.loaded = {}

  def get(self, path, default=None):
    if path in self.loaded:
      return self.loaded[path]
    if path not in self.entries:
      return default
    return next(self.read([path]))[1]

  def read(self, paths):
    """Yield each path with its bytes, in order."""
    paths = list(paths)
    for path, data in zip(paths, self.store.read_all(
        [self.entries[path][1] for path in paths])):
      if data is None:
        raise RecordsError("missing Git object for " + path, 5)
      yield path, data

  def load(self, paths):
    """Keep these files in memory, which is faster than reading each."""
    self.loaded = dict(self.read(paths))

  def changed(self, other):
    """Paths whose content or mode differs between two trees."""
    return {path for path, _ in self.entries.items() ^ other.entries.items()}


class Store:
  """One records repository, read through a single `git cat-file`."""

  def __init__(self, root):
    self.root = root
    self.reader = None
    self.trees = OrderedDict()

  def close(self):
    if self.reader:
      self.reader.stdin.close()
      self.reader.stdout.close()
      self.reader.wait()
      self.reader = None

  def read(self, name):
    """The bytes of an object ID or COMMIT:PATH, or None if missing."""
    return next(self.read_all([name]))

  def read_all(self, names):
    if not self.reader:
      self.reader = subprocess.Popen(
        ["git", "-C", str(self.root), "-c", "core.fsmonitor=false", "-c",
         "gc.auto=0", "cat-file", "--batch"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True)
    # A request must fit in the pipe while Git is still busy replying.
    for start in range(0, len(names), 64):
      part = names[start:start + 64]
      try:
        self.reader.stdin.write("".join(n + "\n" for n in part).encode())
        self.reader.stdin.flush()
        # Take every reply before yielding any: a caller may stop early.
        replies = []
        for name in part:
          header = self.reader.stdout.readline()
          if header.endswith(b" missing\n"):
            replies.append(None)
            continue
          size = int(header.split()[2])
          data = self.reader.stdout.read(size + 1)
          if len(data) != size + 1:
            raise ValueError("short read")
          replies.append(data[:-1])
      except (OSError, ValueError, IndexError) as exc:
        raise RecordsError("cannot read Git objects: " + str(exc), 5) from exc
      yield from replies

  def tree(self, commit):
    """The files of a commit, given its full ID."""
    if commit not in self.trees:
      entries = {}
      for item in git_paths(self.root, "ls-tree", "-r", "-z", commit):
        meta, path = item.split("\t", 1)
        mode, _, blob = meta.split()
        entries[path] = mode, blob
      self.keep(commit, entries)
    self.trees.move_to_end(commit)
    return self.trees[commit]

  def keep(self, commit, entries):
    """Remember the newest few trees. Others can be read again."""
    self.trees[commit] = Tree(self, entries)
    while len(self.trees) > KEEP_TREES:
      self.trees.popitem(last=False)

  def delta(self, commit):
    """What one commit did: {path: (mode, blob ID), or None if removed}."""
    fields = git_paths(self.root, "diff-tree", "-r", "-z", "--no-commit-id",
                       "--no-renames", commit)
    result = {}
    for meta, path in zip(fields[::2], fields[1::2]):
      _, mode, _, blob, action = meta.split()
      result[path] = None if action == "D" else (mode, blob)
    return result

  def add(self, data):
    return git(self.root, "hash-object", "-w", "--stdin",
               data=data)[1].strip()

  def rewrite(self, original, parent, entries, timeout, subject=None):
    """Commit entries on parent with the original's author and message.

    Like `git commit -C`, this signs if configured and refuses to make an
    empty commit, so a duplicate patch cannot disappear.
    """
    for path in filter(undecodable, entries):
      raise RecordsError("path is not UTF-8: " + ascii(path), 5)
    if not self.tree(parent).changed(Tree(self, entries)):
      raise RecordsError("nothing left to commit when replaying " + original)
    with tempfile.TemporaryDirectory() as temp:
      env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
      git(self.root, "update-index", "-z", "--index-info", env=env,
          data="".join(f"{mode} {blob}\t{path}\0" for path, (mode, blob)
                       in entries.items()).encode())
      tree = git(self.root, "write-tree", env=env)[1].strip()
    header, _, message = self.read(original).partition(b"\n\n")
    if subject is not None:
      message = subject + message[message.index(b"\n"):]
    author = re.search(rb"^author (.*) <(.*)> (\d+ [+-]\d+)$", header, re.M)
    if not author:
      raise RecordsError("cannot read the author of " + original, 5)
    name, email, when = map(os.fsdecode, author.groups())
    encoding = re.search(rb"^encoding (\S+)$", header, re.M)
    sign = git(self.root, "config", "--type=bool", "--get", "commit.gpgsign",
               check=False)[1].strip() == "true"
    commit = git(
      self.root, "-c", "i18n.commitEncoding=" + (
        os.fsdecode(encoding[1]) if encoding else "UTF-8"),
      "commit-tree", *(["-S"] if sign else []), "-p", parent, tree,
      data=message, timeout=timeout,
      env={"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
           "GIT_AUTHOR_DATE": "@" + when})[1].strip()
    self.keep(commit, dict(entries))
    return commit
