"""Shared process locks for the core and local desktop file operations."""

from contextlib import contextmanager
import hashlib
import os
import stat
import sys
import tempfile


def directory_lock(folder):
  return export_lock('dir:' + os.path.normcase(os.path.realpath(folder)))


@contextmanager
def export_lock(resource):
  """Process-scoped advisory lock. The OS releases it even on GUI kill."""
  key = hashlib.sha256(resource.encode('utf-8')).hexdigest()
  # POSIX temporary directories are commonly shared. One user's 0700
  # directory must not prevent a second user from starting an export.
  name = 'gyb-locks' if os.name == 'nt' else 'gyb-locks-%d' % os.geteuid()
  directory = os.path.join(tempfile.gettempdir(), name)
  os.makedirs(directory, mode=0o700, exist_ok=True)
  if os.name != 'nt':
    info = os.lstat(directory)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
        or info.st_mode & 0o077):
      sys.exit('临时锁目录不安全，请改用本人拥有且仅本人可访问的临时目录。')
  with open(os.path.join(directory, key), 'a+b') as handle:
    try:
      if os.name == 'nt':
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
      else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
      sys.exit('Mailbox or backup folder already in use. Close the other export first.')
    yield
