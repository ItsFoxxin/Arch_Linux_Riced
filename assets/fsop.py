"""Atomic filesystem primitives for fetch-assets.sh and encode-desktop.sh.

Bash cannot open a file without following symlinks, cannot open without the
risk of blocking on a FIFO, and has no atomic "create unless it exists" rename.
These subcommands provide exactly those operations and nothing else. They never
touch the network and never write anywhere except the paths they are given.

  noclobber SRC DST
      Install SRC at DST only if nothing (not even a dangling symlink) exists
      there. Uses link(2), which fails atomically with EEXIST, and falls back to
      renameat2(RENAME_NOREPLACE). SRC is consumed on success.
      exit 0 installed | 17 DST already existed (left untouched) | 1 error

  swap SRC DST IDENT
      Replace the regular file at DST with SRC, but only if DST is still the
      file described by IDENT (dev:ino:size:mtime). renameat2(RENAME_EXCHANGE)
      swaps the two names in one step, then the displaced file (now at SRC) is
      compared with IDENT again; if it differs, the swap is undone. Where
      RENAME_EXCHANGE is unavailable the identity is re-checked immediately
      before an ordinary rename (a microsecond window remains there).
      exit 0 replaced | 4 DST is not the expected file (nothing replaced, the
      swap was undone or never happened) | 1 error
      exit 5 RECOVERY FAILED: the swap happened, the displaced file was not the
      expected one and undoing the swap also failed. DST now holds SRC's content
      and the unexpected file is still at SRC. Nothing is deleted; both paths and
      the errno are printed on stderr and the caller MUST keep SRC.

  lock PATH SECONDS
      Open PATH without following symlinks and without blocking, require a
      regular file, take flock(2) within SECONDS, then hold it until stdin
      reaches EOF. One status line is printed: LOCKED, SYMLINK, SPECIAL, BUSY,
      CHANGING or ERROR <text>. The lock is released when the caller exits or
      closes the pipe, including after SIGKILL.

  ident PATH
      Print dev:ino:size:mtime for PATH (no symlink following); exit 1 if absent.

Test seam (tests only; unset in normal use): FOX_DEN_FSOP_TEST_SEAM is a
comma-separated list of "race" (replace DST with a different file after the
identity check and before the exchange) and "fail-exchange:N" (the Nth
RENAME_EXCHANGE call returns EIO without touching the filesystem). It exists so
the rollback paths can be tested deterministically.

Threat model: a trusted, user-controlled directory and a stable lock pathname.
This is not a defence against an arbitrary same-user process rewriting the
directory at will.
"""
import ctypes
import errno
import fcntl
import os
import signal
import stat
import sys
import time

AT_FDCWD = -100
RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2
UNSUPPORTED = {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
LINK_UNSUPPORTED = UNSUPPORTED | {errno.EPERM, errno.EMLINK, errno.EXDEV}


def ident(st):
    ns = st.st_mtime_ns
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{ns // 10**9}.{ns % 10**9:09d}"


EXCHANGE_CALLS = 0


def seam(name):
    """Return the argument of a test-seam entry (True when it has none), or None."""
    for item in os.environ.get("FOX_DEN_FSOP_TEST_SEAM", "").split(","):
        key, _, value = item.partition(":")
        if key == name:
            return value or True
    return None


def renameat2(src, dst, flags):
    """Return 0 on success or the errno of the failure."""
    global EXCHANGE_CALLS
    if flags & RENAME_EXCHANGE:
        EXCHANGE_CALLS += 1
        if str(EXCHANGE_CALLS) == seam("fail-exchange"):
            return errno.EIO
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        return errno.ENOSYS
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if fn(AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), flags) == 0:
        return 0
    return ctypes.get_errno()


def say(message):
    print(message, file=sys.stderr)


def cmd_noclobber(src, dst):
    try:
        os.link(src, dst, follow_symlinks=False)
    except FileExistsError:
        return 17
    except OSError as exc:
        if exc.errno not in LINK_UNSUPPORTED:
            say(f"fsop: cannot link {dst}: {exc.strerror}")
            return 1
        err = renameat2(src, dst, RENAME_NOREPLACE)
        if err == 0:
            return 0
        if err == errno.EEXIST:
            return 17
        say("fsop: this filesystem supports neither hard links nor renameat2; "
            "cannot install without risking an overwrite")
        return 1
    try:
        os.unlink(src)
    except OSError:
        pass  # the private work directory is removed by the caller
    return 0


def cmd_swap(src, dst, expected):
    try:
        st = os.lstat(dst)
    except OSError:
        return 4
    if not stat.S_ISREG(st.st_mode) or ident(st) != expected:
        return 4
    if seam("race"):
        racer = f"{dst}.fsop-race-{os.getpid()}"
        with open(racer, "w") as handle:
            handle.write("file that appeared during the swap")
        os.replace(racer, dst)
    err = renameat2(src, dst, RENAME_EXCHANGE)
    if err == 0:
        try:
            displaced = os.lstat(src)
        except OSError:
            displaced = None
        if displaced is None or not stat.S_ISREG(displaced.st_mode) or ident(displaced) != expected:
            back = renameat2(src, dst, RENAME_EXCHANGE)  # put back what was there
            if back != 0:
                say(f"fsop: RECOVERY FAILED: {dst} now holds the new file but it held an "
                    f"unexpected file that is preserved at {src}; undoing the swap failed: "
                    f"{os.strerror(back)}. Nothing was deleted.")
                return 5
            return 4
        return 0
    if err not in UNSUPPORTED:
        say(f"fsop: cannot replace {dst}: {os.strerror(err)}")
        return 1
    try:
        st = os.lstat(dst)
        if not stat.S_ISREG(st.st_mode) or ident(st) != expected:
            return 4
        os.rename(src, dst)
    except OSError as exc:
        say(f"fsop: cannot replace {dst}: {exc.strerror}")
        return 1
    return 0


def open_lock(path):
    """Return (fd, None) or (None, status)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY
    for _ in range(3):
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            try:
                fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                continue
            except OSError as exc:
                return None, f"ERROR cannot create lock file: {exc.strerror}"
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, "SYMLINK"
            return None, f"ERROR cannot open lock file: {exc.strerror}"
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None, "SPECIAL"
        return fd, None
    return None, "CHANGING"


def cmd_lock(path, seconds):
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # the caller decides how to stop
    deadline = time.monotonic() + seconds
    for _ in range(5):
        fd, status = open_lock(path)
        if fd is None:
            print(status, flush=True)
            return 0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    print(f"ERROR flock failed: {exc.strerror}", flush=True)
                    return 0
                if time.monotonic() >= deadline:
                    print("BUSY", flush=True)
                    return 0
                time.sleep(0.05)
        try:
            now = os.lstat(path)
            same = stat.S_ISREG(now.st_mode) and (now.st_dev, now.st_ino) == (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
        except OSError:
            same = False
        if same:
            print("LOCKED", flush=True)
            while os.read(0, 4096):
                pass
            return 0
        os.close(fd)  # the pathname now names another file: lock that one instead
    print("CHANGING", flush=True)
    return 0


def main(argv):
    try:
        if argv[1] == "noclobber" and len(argv) == 4:
            return cmd_noclobber(argv[2], argv[3])
        if argv[1] == "swap" and len(argv) == 5:
            return cmd_swap(argv[2], argv[3], argv[4])
        if argv[1] == "lock" and len(argv) == 4:
            return cmd_lock(argv[2], float(argv[3]))
        if argv[1] == "ident" and len(argv) == 3:
            print(ident(os.lstat(argv[2])))
            return 0
    except (IndexError, ValueError):
        pass
    except OSError:
        return 1
    say(__doc__)
    return 64


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
