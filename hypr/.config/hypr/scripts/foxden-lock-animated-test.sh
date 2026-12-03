#!/usr/bin/env bash
# Manual preview only. Never bind this to the production lock hotkey.
set -Eeuo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
command -v python3 >/dev/null || { echo 'Missing requirement: python3' >&2; exit 1; }
# Replace Bash so signals reach the supervisor even while Hyprlock is running.
exec python3 - "$script_dir" <<'PY'
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid

OUTPUT = 'eDP-1'
OPTION = 'misc:session_lock_xray'
MARKER = 'foxden-animated-lock.recovery'
GUARD = 'foxden-animated-lock.lock'
video = Path(os.environ.get('FOX_DEN_LOCK_VIDEO', str(Path.home() / 'Pictures/Wallpapers/FoxDen/foxden_hyprlock_animated.mp4')))
cfg = Path(os.environ.get('FOX_DEN_LOCK_CONFIG', str(Path(sys.argv[1]) / '../hyprlock-animated.conf')))
interrupted = 0


def log(message):
    print(message, file=sys.stderr, flush=True)


def on_signal(signum, _frame):
    global interrupted
    interrupted = interrupted or signum


def checkpoint():
    if interrupted:
        raise RuntimeError('Launcher interrupted')


def ipc(*args):
    return subprocess.run(['hyprctl', *args], capture_output=True, text=True,
                          check=True, timeout=3).stdout


def locked():
    """An IPC snapshot, never independent proof of authentication."""
    value = ipc('locked').strip().lower()
    if value not in ('true', 'false'):
        raise RuntimeError('Unrecognized compositor lock-state response: ' + repr(value))
    return value == 'true'


def xray(expected):
    return [line for line in ipc('getoption', OPTION).splitlines() if line.startswith('bool:')] == [f'bool: {str(expected).lower()}']


def set_xray(value):
    ipc('eval', 'hl.config({ misc = { session_lock_xray = ' + str(value).lower() + ' } })')
    if not xray(value):
        raise RuntimeError(f'Could not confirm session_lock_xray={str(value).lower()}')


def single_monitor():
    monitors = json.loads(ipc('-j', 'monitors'))
    if len(monitors) != 1 or monitors[0]['name'] != OUTPUT:
        raise RuntimeError('Preview requires only eDP-1 enabled')


def workspace():
    return json.loads(ipc('-j', 'activeworkspace'))


def focus(target):
    ipc('dispatch', 'hl.dsp.focus({ workspace = ' + target + ' })')


def verify_temp(name):
    single_monitor()
    if workspace()['name'] != name:
        raise RuntimeError('Temporary workspace is not active')
    if any(c['workspace']['name'] == name for c in json.loads(ipc('-j', 'clients'))):
        raise RuntimeError('Temporary workspace contains clients')


def check_compatibility():
    if sys.version_info < (3, 9) or sys.platform != 'linux':
        raise RuntimeError('Requires Linux and Python 3.9 or newer')
    if not all((hasattr(os, name) for name in ('pidfd_open', 'O_NOFOLLOW', 'O_CLOEXEC', 'O_DIRECTORY'))):
        raise RuntimeError('Required Linux pidfd and secure file APIs unavailable')
    if not hasattr(signal, 'pidfd_send_signal'):
        raise RuntimeError('Python signal.pidfd_send_signal unavailable')
    # This runtime check is stronger than guessing support from kernel release.
    fd = os.pidfd_open(os.getpid(), 0)
    os.close(fd)


def checked_file(fd):
    st = os.fstat(fd)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or st.st_nlink != 1 or st.st_mode & 0o077):
        raise RuntimeError('Unsafe preview runtime file')
    return st


def runtime_guard():
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    st = runtime.lstat()
    if (not runtime.is_absolute() or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.getuid() or st.st_mode & 0o077):
        raise RuntimeError('XDG_RUNTIME_DIR must be a private, owned directory')
    dirfd = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    guardfd = None
    try:
        guardfd = os.open(GUARD, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=dirfd)
        checked_file(guardfd)
        fcntl.flock(guardfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Validate no path replacement between fstat and acquiring the lock.
        cur = os.stat(GUARD, dir_fd=dirfd, follow_symlinks=False)
        if cur.st_ino != os.fstat(guardfd).st_ino or cur.st_dev != os.fstat(guardfd).st_dev:
            raise RuntimeError('Guard file replaced while acquiring lock')
        return dirfd, guardfd, runtime / MARKER
    except BaseException:
        if guardfd is not None:
            os.close(guardfd)
        os.close(dirfd)
        raise


class Preview:
    def __init__(self, marker, dirfd):
        self.marker = marker
        self.dirfd = dirfd
        self.marker_fd = None
        self.name = 'foxden-lock-test-' + uuid.uuid4().hex
        self.previous = None
        self.player = None
        self.pidfd = None
        self.xray_attempted = False
        self.lock = None
        self.lock_observed = False
        self.lock_normal = False
        self.marked = False

    def marker_valid(self):
        if self.marker_fd is None:
            raise RuntimeError('Recovery marker descriptor lost')
        own = checked_file(self.marker_fd)
        path = os.stat(MARKER, dir_fd=self.dirfd, follow_symlinks=False)
        if (not stat.S_ISREG(path.st_mode) or path.st_uid != os.getuid()
                or path.st_nlink != 1 or path.st_mode & 0o077
                or (own.st_dev, own.st_ino) != (path.st_dev, path.st_ino)):
            raise RuntimeError('Recovery marker replaced or manipulated')

    def marker_write(self, text):
        self.marker_valid()
        data = text.encode('utf-8')
        while data:
            written = os.write(self.marker_fd, data)
            if written <= 0:
                raise RuntimeError('Recovery marker short write')
            data = data[written:]
        os.fsync(self.marker_fd)

    def mark(self):
        self.marker_fd = os.open(MARKER, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                 | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.dirfd)
        self.marked = True
        self.marker_write(f'launcher={os.getpid()}\nprevious={self.previous}\ntemporary={self.name}\n')

    def run(self):
        log('Preflight')
        check_compatibility()
        for cmd in ('hyprctl', 'hyprlock', 'mpvpaper'):
            if not shutil.which(cmd):
                raise RuntimeError('Missing requirement: ' + cmd)
        for path in (video, cfg):
            if not path.is_file() or not os.access(path, os.R_OK):
                raise RuntimeError('Missing or unreadable local file: ' + str(path))
        single_monitor()
        self.previous = workspace()['id']
        if type(self.previous) is not int or self.previous <= 0:
            raise RuntimeError('Start from a numbered workspace')
        if not xray(False):
            raise RuntimeError('Session lock xray must start disabled')
        if locked():
            raise RuntimeError('Session already locked; refusing preview')
        checkpoint()
        self.mark()
        log('Selecting temporary workspace')
        focus('"name:' + self.name + '"')
        verify_temp(self.name)
        checkpoint()
        log('Starting preview-owned player')
        self.player = subprocess.Popen(['mpvpaper', '--layer', 'overlay', '-o',
            'no-audio --loop-file=inf --panscan=1.0', OUTPUT, str(video)],
            stdin=subprocess.DEVNULL, start_new_session=True)
        # Popen remains the sole reaper; the direct child PID cannot be recycled
        # while unreaped. This allows a narrowly scoped fallback if pidfd_open fails.
        try:
            self.pidfd = os.pidfd_open(self.player.pid, 0)
        except OSError as exc:
            raise RuntimeError(f'Could not acquire player pidfd: {exc}') from exc
        self.marker_write(f'player={self.player.pid}\n')
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            checkpoint()
            if self.player.poll() is not None:
                raise RuntimeError('Player exited during startup')
            time.sleep(0.05)
        verify_temp(self.name)
        checkpoint()
        if not xray(False) or self.player.poll() is not None or locked():
            raise RuntimeError('Pre-lock readiness changed')
        log('Enabling temporary xray (player liveness does not prove opacity)')
        self.xray_attempted = True
        set_xray(True)
        verify_temp(self.name)
        checkpoint()
        if self.player.poll() is not None or locked():
            raise RuntimeError('Player or compositor state changed before lock')
        log('Starting Hyprlock (never terminate the lock to recover)')
        self.lock = subprocess.Popen(['hyprlock', '--config', str(cfg)],
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.lock.poll() is None:
            if locked():
                self.lock_observed = True
                break
            time.sleep(0.05)
        if not self.lock_observed:
            # If a lock process is still running, do not automatically kill it.
            raise RuntimeError('Could not observe compositor locked state')
        player_lost = False
        while True:
            if not player_lost and self.player.poll() is not None:
                player_lost = True
                log('WARNING: preview player exited while locked; confidentiality cannot be assured')
            try:
                result = self.lock.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                pass
        self.lock_normal = result == 0
        if not self.lock_normal:
            raise RuntimeError(f'Hyprlock abnormal exit ({result}); safe unlock not established')
        if locked():
            raise RuntimeError('Hyprlock returned zero while compositor remains locked')
        if player_lost or self.player.poll() is not None:
            raise RuntimeError('Player exited before ordinary cleanup')
        checkpoint()

    def _owned_player_stop(self):
        if self.player is None:
            return
        if self.player.poll() is not None:
            return
        if self.pidfd is not None:
            try:
                signal.pidfd_send_signal(self.pidfd, signal.SIGTERM)
            except ProcessLookupError:
                pass
        else:
            # Sole reaper: if poll says running, the child has not been reaped;
            # its PID cannot yet be reassigned. No process-name or marker-PID kills.
            self.player.terminate()
        try:
            self.player.wait(timeout=2)
        except subprocess.TimeoutExpired:
            if self.pidfd is not None:
                try:
                    signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                self.player.kill()
            self.player.wait(timeout=2)

    def cleanup(self):
        if not self.marked:
            return True
        try:
            self.marker_valid()
            if self.lock is not None:
                if self.lock.poll() is None:
                    raise RuntimeError('Hyprlock still active; no visual cleanup permitted')
                if not self.lock_normal or not self.lock_observed:
                    raise RuntimeError('Abnormal/unobserved lock lifecycle; no visual cleanup permitted')
                if locked():
                    raise RuntimeError('Compositor still reports locked; no visual cleanup permitted')
            elif locked():
                raise RuntimeError('Compositor unexpectedly locked; no visual cleanup permitted')
            if self.xray_attempted:
                set_xray(False)
            elif not xray(False):
                raise RuntimeError('Unexpected xray state; leave overlay unchanged')
            log('Cleanup: xray=false observed; stopping only the preview-owned child')
            self._owned_player_stop()
            if self.player is not None and self.player.poll() is None:
                raise RuntimeError('Owned player did not exit')
            # No compositor API here establishes that the overlay surface vanished.
            single_monitor()
            current = workspace()
            if current.get('name') == self.name:
                if self.lock is not None and locked():
                    raise RuntimeError('Lock state changed before workspace restoration')
                single_monitor()
                if workspace().get('name') != self.name:
                    raise RuntimeError('Workspace changed during restoration preflight')
                focus(str(self.previous))
                if workspace().get('id') != self.previous:
                    raise RuntimeError('Original workspace was not observed after dispatch')
            elif current.get('id') != self.previous:
                raise RuntimeError('Workspace switched unexpectedly; no restoration attempted')
            if self.lock is not None and locked():
                raise RuntimeError('Compositor lock reappeared before cleanup completion')
            self.marker_valid()
            os.unlink(MARKER, dir_fd=self.dirfd)
            self.marked = False
            log('Process-level cleanup completed: xray=false observed; owned player exit observed if launched; workspace state observed. Visual overlay disappearance and PAM authentication NOT verified.')
            return True
        except Exception as exc:
            log(f'DEGRADED RECOVERY: {exc}; marker retained where possible at {self.marker}. No display confidentiality guarantee; recover only after safe unlock.')
            return False


def main():
    os.umask(0o077)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    try:
        dirfd, guardfd, marker = runtime_guard()
    except BlockingIOError:
        log('Another animated preview is running')
        return 1
    except Exception as exc:
        log(f'Runtime guard failed: {exc}')
        return 1
    preview = Preview(marker, dirfd)
    try:
        try:
            os.stat(MARKER, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            log(f'DEGRADED RECOVERY: unresolved runtime marker {marker}; refusing new preview')
            return 2
        status = 0
        try:
            preview.run()
        except Exception as exc:
            log(f'Preview failed: {exc}')
            status = 1
        if not preview.cleanup():
            return 2
        return 128 + interrupted if interrupted else status
    finally:
        if preview.pidfd is not None:
            os.close(preview.pidfd)
        if preview.marker_fd is not None:
            os.close(preview.marker_fd)
        os.close(guardfd)
        os.close(dirfd)  # Never unlink the guard inode: prevents flock inode races.


sys.exit(main())
PY
