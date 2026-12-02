"""Build a file-only directory view from pinned inodes, never a peer directory bind."""

from contextlib import contextmanager, ExitStack
import errno
import os
from pathlib import Path
import shutil
import stat
import uuid

from . import session


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise OSError("kernel did not report a mount ID")


def mirror(src, dst, mount):
    # Look up one component at a time. Pin the inode before checking its type
    # so a concurrent rename cannot substitute a socket or symlink.
    for name in os.listdir(src):
        try:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=src)
        except (FileNotFoundError, PermissionError):
            continue
        try:
            kind = os.fstat(fd).st_mode
            if not (stat.S_ISDIR(kind) or stat.S_ISREG(kind)) or mount_id(fd) != mount:
                continue
            if stat.S_ISDIR(kind):
                try:
                    child = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=fd)
                except PermissionError:
                    continue
                try:
                    (dst / name).mkdir(mode=0o700)
                    mirror(child, dst / name, mount)
                finally:
                    os.close(child)
            else:
                pinned = f"/proc/self/fd/{fd}"
                # linkat(AT_SYMLINK_FOLLOW) references the already checked inode.
                # Using a dir_fd selects linkat even on Python builds that use link().
                try:
                    os.link(pinned, dst / name, src_dir_fd=src, follow_symlinks=True)
                except FileNotFoundError:
                    continue  # peer unlinked the inode during enumeration
                except OSError as error:
                    if error.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK):
                        raise
                    try:
                        source = open(pinned, "rb")
                    except PermissionError:
                        continue
                    with source, (dst / name).open("xb") as target:
                        shutil.copyfileobj(source, target)
        finally:
            os.close(fd)


@contextmanager
def view(root, current):
    # The lease also lets another launch reap a mirror after SIGKILL.
    with ExitStack() as stack:
        with session.directory_lock(root):
            views = root / ".peer-views"
            views.mkdir(mode=0o700, exist_ok=True)
            session.private_dir(views)
            for old in views.iterdir():
                if len(old.name) != 32 or any(ch not in "0123456789abcdef" for ch in old.name):
                    continue
                try:
                    with session.directory_lock(old, wait=False):
                        shutil.rmtree(old)
                except (BlockingIOError, FileNotFoundError):
                    continue
            temp = views / uuid.uuid4().hex
            temp.mkdir(mode=0o700)
            stack.enter_context(session.directory_lock(temp))
            stack.callback(shutil.rmtree, temp)
        for policy in session.sessions(root):
            directory = root / policy["id"]
            # A v1 home predates peer sharing.
            if policy["id"] == current or policy.get("private", True):
                continue
            dst = temp / directory.name / "home"
            dst.mkdir(parents=True)
            with session.directory_fd(directory) as parent, session.directory_fd(directory / "home") as home:
                if mount_id(home) == mount_id(parent):
                    mirror(home, dst, mount_id(home))
        yield temp
