"""Directory-anchored local file access for contributor tools."""

from contextlib import ExitStack, contextmanager
import os
import secrets
import stat

MAX_BYTES = 1024 * 1024


@contextmanager
def directory(parent, name, *, create=False):
    """Anchor each descent to an open directory, rejecting symbolic links."""
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ValueError("secure directory access is unavailable on this platform")
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def read_source(root, path):
    with ExitStack() as stack:
        parent = stack.enter_context(directory(None, root))
        for part in path.parts[:-1]:
            parent = stack.enter_context(directory(parent, part))
        return read_regular(parent, path.name)


def read_regular(parent, name):
    return read_bytes(parent, name, MAX_BYTES).decode("utf-8")


def read_bytes(parent, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular file")
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file exceeds size limit")
    return data


def create_asset(root, dest, source):
    """Publish a complete file, refusing existing names, including dangling links."""
    with ExitStack() as stack:
        parent = stack.enter_context(directory(None, root))
        for part in dest.parts[:-1]:
            parent = stack.enter_context(directory(parent, part, create=True))
        stage = ".asset-" + secrets.token_hex(16)
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(source)
            os.link(stage, dest.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        finally:
            os.unlink(stage, dir_fd=parent)
